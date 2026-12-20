"""回测引擎（第4单设计 v2.2 §3.4~§3.8）。只读行情库，不写库；结果由调用方经 AnalyticsStore 落库。

每个交易日 d 的顺序：
  T3  撮合上一日产出的意图，按 d 的开盘价成交；买入意图按 (−score, market, code) 排序逐条尝试
  T2  用 d 的收盘价判定持仓退出（hold_days_max / stop_loss_pct / take_profit_pct），产出卖出意图
  T4  用 d 的收盘价估值，写一行 bt_day；当日组合输出里 direction=long 的行产出买入意图（次日撮合）
"""
import datetime
import hashlib
from dataclasses import dataclass

# 门禁 P28：死导入（整模块引用）删除——下方全部走显式符号导入
from core.backtest.matching import (REJECT_BELOW_MIN_LOT, REJECT_BOARD as matching_REJECT_BOARD,
                                    SUPPORTED_BOARDS, Sizing, amount_cents,
                                    fill_reject_reason, limit_prices, order_qty)
from core.context import Ctx
from core.errors import DataError, EnvError
from core.limit_rules import resolve_limit_pct
from core.pipeline import DirectPhaseSource, TradingDaysCache, generate_day
from core.positions_hash import positions_hash
from core.signal import canonical_json, is_valid_date
from selector.engine import apply_selector

CAL_MISSING = "calendar_missing"
CAL_DEGRADED = "calendar_degraded"
DEG_PREV_CLOSE_GAPPED = "prev_close_gapped"
DEG_VALUATION_FROZEN = "valuation_frozen"
REASON_HOLD = "hold_expired"
REASON_STOP = "stop_loss"
REASON_TAKE = "take_profit"
# 门禁 N17：REJECT_BOARD 与 matching 双处定义——统一引用单一来源
REJECT_BOARD = matching_REJECT_BOARD
# 门禁 P33：撮合实际消费 volume/amount_cents——纳入空值前置扫描，
# 否则 NULL volume 被 fill_reject_reason 误标涨跌停锁、NULL amount 让 CLI 把 TypeError 判成 env(2)
SCAN_FIELDS = ("market", "code", "open", "high", "low", "close", "volume", "amount_cents")
_RECENT_SPAN_DAYS = 60      # 先取约两个月的 bar 找「执行日前最近一根」，不够再放宽到全历史


@dataclass(frozen=True)
class FeeModel:
    """费用模型（CLI 里由 cost 包装配）。fees_fn(qty, price, side, exec_date) 返回 §7.2 六个分量
    （缺失为 None）与所用费率配置哈希 profile_hash。"""
    fees_fn: object

    def fees(self, qty, price, side, exec_date) -> dict:
        out = dict(self.fees_fn(qty, price, side, exec_date))
        out.setdefault("profile_hash", "")
        return out


@dataclass
class Position:
    market: str
    code: str
    qty: int
    buy_date: str
    buy_price: float
    state: str = "held"              # held | pending_sell
    # 门禁 P18：原 exit_reason 为只写死字段（成交行取 Intent.exit_reason），已删
    last_close: float | None = None  # 最近一根有 bar 的收盘，用于停牌冻结估值


@dataclass
class Intent:
    side: str
    market: str
    code: str
    signal_date: str
    score: float
    signal_inputs_hash: str
    exit_reason: str | None = None


@dataclass
class DayRow:
    date: str
    cash_cents: int
    market_value_cents: int
    equity_cents: int
    n_positions: int
    n_signals: int
    n_orders: int
    n_fills: int
    n_rejected: int
    n_signals_dup: int
    phase: str
    gate_blocked: int
    inputs_hash: str
    degraded_reasons_json: str


@dataclass
class TradeRow:
    trade_id: str
    market: str
    code: str
    side: str
    signal_date: str
    exec_date: str
    qty: int | None
    price: float | None
    amount_cents: int | None
    commission_cents: int | None
    stamp_tax_cents: int | None
    transfer_fee_cents: int | None
    slippage_cents: int | None
    exit_reason: str | None
    status: str
    reject_reason: str | None
    score: float
    signal_inputs_hash: str


@dataclass
class BacktestResult:
    bt_id: str
    days: list
    trades: list
    degraded_reasons: list          # sorted(set(...))，含日历降级与逐日降级
    cost_complete: bool
    cost_profile_hashes: tuple       # sorted(set(逐笔用到的费率配置哈希))
    combo_rows: dict                 # {date: 当日目标组合输出行}
    rules_hash_by_date: dict          # {date: 当日筛选 rules_hash}，用于 bt_universe_agg_hash


def _sha(obj) -> str:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def _shift(d, days):
    return (datetime.date.fromisoformat(d) - datetime.timedelta(days=days)).isoformat()


def _prev_day(d):
    return _shift(d, 1)


class _FallbackCalendarReader:
    """与 scripts/run.py 同名机制（§6.2/§7.3）：日历不覆盖时回落 daily_kline 实际日期。"""

    def __init__(self, market):
        self._m = market

    def __getattr__(self, name):
        return getattr(self._m, name)

    def trading_days(self, start, end, as_of=None):
        got = self._m.trading_days(start, end, as_of=as_of)
        if not got:
            return self._m.daily_dates(start, end, as_of=as_of)
        # 门禁21#21（high）：区间跨日历起点时底层返回部分列表——head 缺口必须用
        # daily_dates 补齐（同 resolve_calendar），否则 listed_days 少算致全票 filtered_listed
        first = str(got[0])[:10]
        if first > str(start)[:10]:
            head = [str(d)[:10] for d in self._m.daily_dates(str(start)[:10], _prev_day(first), as_of=as_of)
                    if str(d)[:10] < first]
            if head:
                return sorted(set(head) | {str(d) for d in got})
        return got


def resolve_calendar(market, start, end):
    """交易日历。全空 → daily_dates 降级并标 calendar_missing；
    日历起点晚于 start → 缺失段用 daily_dates 并标 calendar_degraded（§3.5）。"""
    full = market.trading_days("0000-00-00", "9999-99-99")
    if not full:
        return market.daily_dates(start, end), [CAL_MISSING]
    cal = [d for d in full if start <= d <= end]
    if full[0] > start:
        # head 段必须截到 end：min(end, 日历首日前一天)——否则历史窗口（V25 支持
        # 2008-09-19 起）会把「start..日历起点」之间的全部年份卷进回测日（真实库实测
        # n_days=3940 的事故即此）。
        head = market.daily_dates(start, min(end, _prev_day(full[0])))
        return head + cal, [CAL_DEGRADED]
    return cal, []


def scan_days_before(market, start, n):
    """start 之前的 n 个交易日（用于空价格扫描的回看段）；日历空时用 daily_dates。"""
    full = market.trading_days("0000-00-00", _prev_day(start))
    if len(full) < n:
        # 门禁21#18(M18)：日历头部覆盖不足 n 天时同样并入 daily_dates，
        # 否则回看段被截短，空价预扫描漏扫日历前的坏 bar（裸 TypeError→exit2）
        fb = market.daily_dates(_shift(start, n * 2 + 10), _prev_day(start))
        full = sorted({str(d) for d in full} | {str(d) for d in fb})
    return full[-n:]


def check_day_data(market, d, min_bars):
    """DQ-1 与空价格扫描（一次截面）。bar 数不足或出现空价格 → DataError。"""
    rows = market.cross_section(d, list(SCAN_FIELDS))
    if len(rows) < min_bars:
        raise DataError(f"DQ-1 min_bars_per_day: {d} 仅 {len(rows)} 条 < {min_bars}")
    for r in rows:
        bad = [f for f in SCAN_FIELDS[2:] if r.get(f) is None]
        if bad:
            raise DataError(f"bar_null_price: {d} {r['market']}{r['code']} {','.join(bad)}")


def _recent_bars(market, market_name, code, d):
    bars = market.bars(market_name, code, _shift(d, _RECENT_SPAN_DAYS), d)
    if bars and not (len(bars) == 1 and bars[-1].date == d):
        return bars
    # 门禁23#19（medium，M19）：窗口内只有执行日一根（复牌>60日）时没有前收，
    # _prev_bar=None 炸 bt_no_prev_close 终止整个回测——「不够再放宽到全历史」
    # 必须按「是否存在前一根」判定，而非仅按窗口全空。
    if bars:
        return market.bars(market_name, code, "0000-00-00", _shift(d, 1)) + bars
    return market.bars(market_name, code, "0000-00-00", d)


def _prev_bar(bars, d):
    """执行日/估值日之前最近的一根 bar（M2 的前收盘来源）；没有返回 None。"""
    return bars[-2] if len(bars) >= 2 and bars[-1].date == d else (bars[-1] if bars and bars[-1].date < d else None)


def _bar_on(bars, d):
    return bars[-1] if bars and bars[-1].date == d else None


def _exit_reason(pos, close, held_days, exit_cfg):
    ret = close / pos.buy_price - 1
    if held_days >= exit_cfg.hold_days_max:
        return REASON_HOLD
    if exit_cfg.stop_loss_pct is not None and ret <= -exit_cfg.stop_loss_pct:
        return REASON_STOP
    if exit_cfg.take_profit_pct is not None and ret >= exit_cfg.take_profit_pct:
        return REASON_TAKE
    return None


def _row_key(r):
    return (-r[5], r[1], r[2])       # 组合行第 6 列是 score，第 2、3 列是 market、code


def run_backtest(market, bt_id, cfg, pipe_cfg, selector_cfg, start, end, fee_model, max_warmup_days):
    """跑一次回测。区间/配置类错误在开跑前抛出。bt_id 由调用方分配。"""
    if not is_valid_date(start) or not is_valid_date(end) or start > end:
        raise EnvError(f"bt_range_invalid: {start} ~ {end}")
    data_as_of = market.data_as_of
    if end > data_as_of:
        raise EnvError(f"bt_range_after_data_as_of: end={end} > data_as_of={data_as_of}")
    if getattr(selector_cfg, "exclude_st", False) and start < data_as_of:
        raise EnvError(f"bt_st_history_unavailable: exclude_st=true 且 {start} 早于 data_as_of={data_as_of}")

    days, degraded = resolve_calendar(market, start, end)

    # 门禁 H3：降级日历必须贯穿到 ctx.market——模块/selector 读 trading_days 也得回落
    if degraded:
        market = _FallbackCalendarReader(market)
    if not days:
        raise EnvError(f"bt_range_no_trading_day: {start} ~ {end}")
    for d in scan_days_before(market, start, max_warmup_days + 2):
        check_day_data(market, d, 0)

    sizing = Sizing(cfg.sizing.position_pct, cfg.sizing.max_positions, cfg.sizing.lot_size,
                     cfg.execution.max_order_amount_cents, cfg.execution.participation_max)
    limit_rules = pipe_cfg.limit_pct_by_board
    idx = {d: i for i, d in enumerate(days)}
    cache = TradingDaysCache(market)          # 一次全量日历后切片（as_of 只是日期上限，与逐日取等价）
    positions, pending, day_rows, trades = {}, [], [], []
    cash = equity_prev = cfg.capital_initial_cents
    profile_hashes, all_degraded, combo_rows, rules_by_date = set(), set(degraded), {}, {}
    seq = {}

    def trade_row(it, exec_date, status, qty=None, price=None, amount=None, fee=None, reason=None):
        n = seq[exec_date] = seq.get(exec_date, 0) + 1
        return TradeRow(
            f"{exec_date}-{n:03d}", it.market, it.code, it.side, it.signal_date, exec_date, qty, price, amount,
            *(None if fee is None else fee.get(k) for k in
              ("commission_cents", "stamp_tax_cents", "transfer_fee_cents", "slippage_cents")),
            it.exit_reason, status, reason, it.score, it.signal_inputs_hash)

    for i, d in enumerate(days):
        check_day_data(market, d, cfg.dq_min_bars_per_day)
        n_orders = n_fills = n_rejected = 0
        day_deg = set()
        orders = [x for x in pending if x.side == "sell"] + sorted(
            (x for x in pending if x.side == "buy"), key=lambda x: (-x.score, x.market, x.code))
        for it in orders:
            pos = positions.get((it.market, it.code))
            if it.side == "buy" and len(positions) >= sizing.max_positions:
                continue                  # M7：持仓已满，不再尝试，不产生成交行
            n_orders += 1
            if it.side == "sell" and (pos is None or pos.buy_date >= d):
                raise DataError(f"bt_sell_before_buy: {it.code} buy_date>=exec_date {d}")
            meta = market.meta(it.market, it.code)
            reason = None
            if meta is None or meta.board not in SUPPORTED_BOARDS:
                reason = REJECT_BOARD
            bars = _recent_bars(market, it.market, it.code, d)
            bar_e, bar_p = _bar_on(bars, d), _prev_bar(bars, d)
            if reason is None and bar_p is None:
                raise DataError(f"bt_no_prev_close: {it.market}{it.code} 执行日 {d} 之前没有 bar")
            if i > 0 and bar_p is not None and bar_p.date != days[i - 1]:   # 门禁 P12：首日无前邻日
                day_deg.add(DEG_PREV_CLOSE_GAPPED)        # M2：前收盘有日期缺口
            qty = price = amount = fee = None
            if reason is None:
                pct = resolve_limit_pct(limit_rules, meta.board, meta.is_st, d)
                up, down = limit_prices(bar_p.close, pct)
                reason = fill_reject_reason(it.side, bar_e, up, down)
            if reason is None and it.side == "sell":
                qty = pos.qty
            if reason is None and it.side == "buy":
                qty = order_qty(sizing, cash, equity_prev, bar_e.open, bar_e.amount_cents)
                # 买入预算须同时覆盖成交额与手续费：按手递减，直到 成交额 + 费用 ≤ 可用现金
                while qty > 0:
                    amt = amount_cents(qty, bar_e.open)
                    if amt + _fee_sum(fee_model.fees(qty, bar_e.open, "buy", d)) <= cash:
                        break
                    qty -= sizing.lot_size
                if qty <= 0:
                    reason = REJECT_BELOW_MIN_LOT
            if reason is None:
                price = bar_e.open
                amount = amount_cents(qty, price)
                fee = fee_model.fees(qty, price, it.side, d)
                profile_hashes.add(fee.get("profile_hash", ""))
                if it.side == "buy":
                    cash -= amount + _fee_sum(fee)
                    positions[(it.market, it.code)] = Position(it.market, it.code, qty, d, price)
                else:
                    cash += amount - _fee_sum(fee)
                    del positions[(it.market, it.code)]
                n_fills += 1
            else:
                n_rejected += 1
                if it.side == "sell":
                    pos.state = "held"     # 卖出被拒回持有，次日重判
            # 门禁 N18 判「假」：Intent 契约无数量字段，below-min-lot 尝试量即 0，如实记录
            trades.append(trade_row(it, d, "filled" if reason is None else "rejected",
                                    qty, price, amount, fee, reason))
        pending = []
        snap_hash = None
        for pos in list(positions.values()):
            bars = _recent_bars(market, pos.market, pos.code, d)
            bar_d, bar_p = _bar_on(bars, d), _prev_bar(bars, d)
            if bar_d is None:
                day_deg.add(DEG_VALUATION_FROZEN)
            else:
                if i > 0 and bar_p is not None and bar_p.date != days[i - 1]:
                    day_deg.add(DEG_PREV_CLOSE_GAPPED)
                pos.last_close = bar_d.close
            if pos.state == "held" and bar_d is not None:
                why = _exit_reason(pos, bar_d.close, i - idx[pos.buy_date], cfg.exit)
                if why:
                    pos.state = "pending_sell"
                    if snap_hash is None:
                        snap_hash = positions_hash(
                            [{"market": q.market, "code": q.code, "qty": q.qty,
                              "buy_date": q.buy_date, "buy_price": q.buy_price} for q in positions.values()])
                    pending.append(Intent("sell", pos.market, pos.code, d, 0.0, snap_hash, why))
        sel_ctx = Ctx(date=d, as_of=d, freq="1d", clock="backtest", market=market, universe=[],
                      params={}, logger=None, cache=cache)
        sel = apply_selector(sel_ctx, selector_cfg)
        day = generate_day(market, d, d, pipe_cfg, sel, DirectPhaseSource(), cache=cache,
                           degraded_seed=sel_ctx.degraded_reasons)
        rows = sorted((r for r in day.combo_rows if r[0] == cfg.combo_id), key=_row_key)
        combo_rows[d] = rows
        rules_by_date[d] = sel.rules_hash
        summary = next((s for s in day.combo_summary if s["combo_id"] == cfg.combo_id), None)
        blocked = int(bool(summary and summary.get("gate_blocked")))
        n_dup = 0
        for r in rows:
            if r[4] != "long" or blocked:
                continue
            if (r[1], r[2]) in positions:
                n_dup += 1
                continue
            pending.append(Intent("buy", r[1], r[2], d, r[5], r[8]))
        all_degraded.update(day_deg)
        all_degraded.update(day.degraded_reasons)
        mv = sum(amount_cents(p.qty, p.last_close) for p in positions.values() if p.last_close is not None)  # 门禁 P13：分币走 Decimal
        deg = sorted(set(day.degraded_reasons) | day_deg)
        day_rows.append(DayRow(
            d, cash, mv, cash + mv, len(positions), len(rows), n_orders, n_fills, n_rejected, n_dup,
            day.phase, blocked, _sha({"combo_rows": [r[:8] for r in rows], "phase": day.phase,
                                      "rules_hash": day.rules_hash, "pool_hash": day.pool_hash,
                                      "degraded": deg}), canonical_json(deg)))
        equity_prev = cash + mv
    for it in pending:                    # 末日产出的意图不再撮合：expired 行 exec_date 记意图产生日
        trades.append(trade_row(it, it.signal_date, "expired"))
    return BacktestResult(bt_id, day_rows, trades, sorted(all_degraded), None,  # 门禁 N22：完整性权威判定在 CLI window_complete，引擎不再冒充
                         tuple(sorted(profile_hashes)), combo_rows, rules_by_date)


def _fee_sum(fee):
    """费用合计：优先用 fee_total_cents；缺失则累加已知分量（未知分量为 0，标 cost_complete=false）。"""
    if fee.get("fee_total_cents") is not None:
        return int(fee["fee_total_cents"])
    return int(sum(v for k, v in fee.items() if k.endswith("_cents") and k != "gross_cents" and v))
