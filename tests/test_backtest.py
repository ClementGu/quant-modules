"""回测引擎 / 配置 / 指标 / 落库 验收测试（第4单设计 v2.2 A-4~A-16、A-30~A-34）。"""

import contextlib
import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import types
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core.analytics import AnalyticsStore
from core.backtest import engine
from core.backtest.config import BacktestConfig, ExitConfig, ExecutionConfig, SizingConfig, load_backtest_config
from core.backtest.matching import amount_cents, limit_prices, order_qty, Sizing
from core.backtest.metrics import compute_metrics
from core.context import Bar, Meta
from core.errors import DataError, EnvError
from core.positions_hash import positions_hash
from core.signal import canonical_json

DAYS = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05", "2024-01-08",
        "2024-01-09", "2024-01-10", "2024-01-11", "2024-01-12"]
CODE = "600001"
LIMIT_RULES = [{"board": "main", "is_st": None, "effective_from": "2020-01-01", "limit_pct": 0.1}]


def stub_fees(slippage=0):
    """万 2.5 佣金（最低 500 分）、卖出印花税 0.0005、过户费 0.00001、滑点可设 None 表示未知。"""
    def fn(qty, price, side, exec_date):
        gross = amount_cents(qty, price)
        comm = max(int(gross * 0.00025 + 0.5), 500)
        stamp = int(gross * 0.0005 + 0.5) if side == "sell" else 0
        transfer = int(gross * 0.00001 + 0.5)
        parts = [comm, stamp, transfer, slippage]
        return {"gross_cents": gross, "commission_cents": comm, "stamp_tax_cents": stamp,
                "transfer_fee_cents": transfer, "slippage_cents": slippage,
                "fee_total_cents": sum(parts) if None not in parts else None, "profile_hash": "p1"}
    return engine.FeeModel(fn)


class FakeMarket:
    """prices: {code: {date: (open, high, low, close, volume)}}；缺省平价 10 元、量 1000 股。"""

    data_as_of = "2024-03-29"

    def __init__(self, prices=None, no_calendar=False, board="main", missing=()):
        self.prices, self.no_calendar, self.board, self.missing = prices or {}, no_calendar, board, set(missing)

    def _codes(self, date):
        return sorted({c for c, p in self.prices.items() if date in p} | {CODE})

    def _bar(self, code, date):
        if (code, date) in self.missing:
            return None
        o, h, low, c, v = self.prices.get(code, {}).get(date, (10.0, 10.0, 10.0, 10.0, 1000.0))
        return Bar("sh", code, date, o, h, low, c, v, int(c * v * 100))

    def bars(self, market, code, start, end, freq="1d", as_of=None):
        return [b for d in DAYS if start <= d <= end for b in [self._bar(code, d)] if b]

    def cross_section(self, date, fields, freq="1d", as_of=None):
        rows = []
        for c in self._codes(date) + ["600009"]:      # 600009 常驻，模拟库里其它始终有 bar 的票
            b = self._bar(c, date)
            if b is None:
                continue
            r = {"market": "sh", "code": c, "date": date, "open": b.open, "high": b.high, "low": b.low,
                 "close": b.close, "volume": b.volume, "amount_cents": b.amount_cents}
            rows.append({f: r.get(f) for f in fields})
        return rows

    def trading_days(self, start, end, as_of=None):
        return [] if self.no_calendar else [d for d in DAYS if start <= d <= end]

    def daily_dates(self, start, end, as_of=None):
        return [d for d in DAYS if start <= d <= end]

    def meta(self, market, code):
        return Meta("sh", code, code, self.board, 0, "2020-01-01")

    def close(self):
        pass


def make_cfg(**over):
    base = dict(
        name="t", combo_id="c1", selector_config="selector/universe.backtest.yaml",
        capital_initial_cents=1_000_000,
        sizing=SizingConfig("fixed_pct", 0.5, 5, 100),
        execution=ExecutionConfig("next_open", 100_000_000, 1.0, True),
        exit=ExitConfig(5, None, 0.05), cost_profile="cost", dq_min_bars_per_day=1, params_hash="h",
    )
    base.update(over)
    return BacktestConfig(**base)


def run(market, cfg, signals, fee=None, gate_blocked=False, selector=None):
    """signals: {date: [(code, score), ...]}；selector 可传带 exclude_st 的对象。"""
    def gen(m, date, as_of, pipe_cfg, sel, ps, cache=None, clock="backtest", degraded_seed=()):
        rows = tuple(("c1", "sh", c, date, "long", s, 0.9, "{}", f"h-{date}-{c}") for c, s in signals.get(date, []))
        return SimpleNamespace(date=date, combo_rows=rows, phase="normal", rules_hash="r", pool_hash="p",
                               degraded_reasons=tuple(degraded_seed),
                               combo_summary=({"combo_id": "c1", "gate_blocked": gate_blocked},))

    def sel_fn(ctx, cfg_):
        return selector or SimpleNamespace(pool=[("sh", CODE)], rules_hash="rh", pool_hash="p", counts={})

    pipe = SimpleNamespace(limit_pct_by_board=LIMIT_RULES)
    with mock.patch.object(engine, "generate_day", gen), mock.patch.object(engine, "apply_selector", sel_fn):
        return engine.run_backtest(market, "bt-x", cfg, pipe, selector or SimpleNamespace(exclude_st=False),
                                   DAYS[0], DAYS[-1], fee or stub_fees(), 20)


def filled(res):
    return [t for t in res.trades if t.status == "filled"]


def prices_series(closes, code=CODE):
    """closes: {date: (open, close)}，其余日沿用前收盘。"""
    out, last = {}, 10.0
    for d in DAYS:
        o, c = closes.get(d, (last, last))
        out.setdefault(code, {})[d] = (o, max(o, c), min(o, c), c, 1000.0)
        last = c
    return out


def check(name, cond, detail=""):
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    print(f"  PASS {name}")


class _LateCalMarket:
    """日历只覆盖近期：历史窗口回测日必须截到 end（resolve_calendar head 边界回归）。"""
    ALL = [f"2024-12-{d:02d}" for d in range(11, 21)] + [f"2008-{m:02d}-{d:02d}"
                                                         for m, ds in ((9, range(22, 27)), (10, range(9, 11))) for d in ds]

    def trading_days(self, start, end, as_of=None):
        return [d for d in self.ALL if d >= "2024-12-11" and start <= d <= end]

    def daily_dates(self, start, end, as_of=None):
        return sorted(d for d in self.ALL if start <= d <= end)


def test_resolve_calendar_head_clipped_to_end():
    days, deg = engine.resolve_calendar(_LateCalMarket(), "2008-09-22", "2008-10-10")
    assert days == _LateCalMarket().daily_dates("2008-09-22", "2008-10-10"), days
    assert len(days) == 7, days
    assert deg == [engine.CAL_DEGRADED]


def test_window_cost_hash_zero_trade_uses_selected_versions():
    """零成交窗口：cost_profile_hash = 本窗口逐日实际选中的版本（不回退全版本聚合）。"""
    import importlib.util
    from types import SimpleNamespace
    # 真实 cost 包路径（test_cli_end_to_end 的假 cost 已用 _fake_cost 还原，不再泄漏）
    assert not getattr(sys.modules.get("cost"), "_fake", False), "假 cost 残留，用例顺序/还原有回归"
    spec = importlib.util.spec_from_file_location(
        "bt_cli", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "backtest.py"))
    bt = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bt)
    profiles = [("2008-09-19", "p1", {}, "shaA"), ("2023-08-28", "p2", {}, "shaB"),
                ("2026-12-17", "p3", {}, "shaC")]
    r23 = SimpleNamespace(cost_profile_hashes=(), rules_hash_by_date={"2023-09-01": "x", "2023-09-05": "x"})
    assert bt._window_cost_hash(r23, profiles, SimpleNamespace(start="2023-08-29", end="2023-09-05")) == "shaB"
    r08 = SimpleNamespace(cost_profile_hashes=(), rules_hash_by_date={"2008-09-22": "x"})
    assert bt._window_cost_hash(r08, profiles, SimpleNamespace(start="2008-09-22", end="2008-10-10")) == "shaA"
    mix = SimpleNamespace(cost_profile_hashes=(), rules_hash_by_date={"2008-09-22": "x", "2023-09-01": "x"})
    import hashlib
    assert bt._window_cost_hash(mix, profiles, SimpleNamespace(start="a", end="b")) == \
        hashlib.sha256(b"shaA\nshaB").hexdigest()


def test_hand_calc():
    """A-13：2 个交易日、1 笔完整买卖，费率全已知，指标与手算逐位相等。"""
    p = prices_series({"2024-01-04": (10.0, 11.0), "2024-01-05": (11.0, 11.0)})
    res = run(FakeMarket(p), make_cfg(), {"2024-01-03": [(CODE, 0.9)]})
    tr = filled(res)
    check("A-13 两笔成交", len(tr) == 2 and [t.side for t in tr] == ["buy", "sell"], tr)
    b, s = tr
    check("A-13 买入数量 500 股", b.qty == 500 and b.exec_date == "2024-01-04", (b.qty, b.exec_date))
    check("A-13 买入费用 505 分", (b.commission_cents, b.transfer_fee_cents, b.stamp_tax_cents) == (500, 5, 0))
    check("A-13 卖出费用 781 分", (s.commission_cents, s.stamp_tax_cents, s.transfer_fee_cents) == (500, 275, 6))
    check("A-13 止盈原因", s.exit_reason == "take_profit" and s.exec_date == "2024-01-05")
    check("A-13 行标识", [t.trade_id for t in tr] == ["2024-01-04-001", "2024-01-05-001"])
    day4 = next(r for r in res.days if r.date == "2024-01-04")
    check("A-13 当日行计数", (day4.n_orders, day4.n_fills, day4.n_positions, day4.n_signals) == (1, 1, 1, 0))
    m = compute_metrics(res.days, res.trades, 1_000_000, True)
    exp = {"total_return_pct": round(1_048_714 / 1_000_000 * 100 - 100, 4), "win_rate": 1.0,
           "total_fee_cents": 1286, "n_closed": 1, "avg_hold_days": 1.0, "profit_factor": None,
           # 峰值是 1/4 收盘按 11 元估值，1/5 卖出扣费后回落
           "max_drawdown_pct": round((1_048_714 / 1_049_495 - 1) * 100, 4), "max_dd_peak": "2024-01-04",
           "max_dd_end": "2024-01-05", "turnover_total": 1.05, "relative_rank_only": 0}
    for k, v in exp.items():
        check(f"A-13 {k}", m[k] == v, (m[k], v))
    check("A-13 末日元", res.days[-1].equity_cents == 1_048_714, res.days[-1].equity_cents)
    check("A-13 买入行哈希=当日组合输出行哈希", b.signal_inputs_hash == "h-2024-01-03-600001")
    check("A-13 卖出行哈希=意图产生日持仓哈希",
          s.signal_inputs_hash == positions_hash([{"market": "sh", "code": CODE, "qty": 500,
                                                   "buy_date": "2024-01-04", "buy_price": 10.0}]))


def test_fill_rules():
    """A-4/A-5/A-6/A-30：涨停买不到、跌停卖不出（逐日一行拒绝）、执行日无 bar、持有到期。"""
    p = prices_series({"2024-01-04": (11.0, 11.0)})
    res = run(FakeMarket(p), make_cfg(), {"2024-01-03": [(CODE, 0.9)]})
    t = res.trades[0]
    check("A-4 开盘涨停买入被拒", t.status == "rejected" and t.reject_reason == "buy_limit_up_locked", t)
    check("A-4 被拒买入不重试", len(res.trades) == 1)

    p = prices_series({"2024-01-03": (10.0, 10.0), "2024-01-04": (10.0, 11.0),
                       "2024-01-05": (9.9, 9.9), "2024-01-08": (9.9, 9.9), "2024-01-09": (11.0, 11.0)})
    res = run(FakeMarket(p), make_cfg(), {"2024-01-03": [(CODE, 0.9)]})
    st = [(t.exec_date, t.side, t.status, t.reject_reason) for t in res.trades]
    # 1/5 跌停被拒后回持有；1/5、1/8 收盘不再满足止盈（次日重判不挂单），1/9 收盘 11 元再触发，1/10 卖出
    check("A-6 跌停拒绝后次日重判", st == [("2024-01-04", "buy", "filled", None),
                                      ("2024-01-05", "sell", "rejected", "sell_limit_down_locked"),
                                      ("2024-01-10", "sell", "filled", None)], st)
    d5 = next(r for r in res.days if r.date == "2024-01-05")
    check("A-6 当日行拒绝计数", (d5.n_orders, d5.n_rejected, d5.n_fills) == (1, 1, 0))

    p = prices_series({"2024-01-04": (10.0, 10.0), "2024-01-05": (10.0, 10.0)})
    res = run(FakeMarket(p, missing={(CODE, "2024-01-04")}), make_cfg(), {"2024-01-03": [(CODE, 0.9)]})
    t = res.trades[0]
    check("A-5 执行日无 bar 拒绝", t.status == "rejected" and t.reject_reason == "no_bar_on_exec_day", t)

    res = run(FakeMarket(), make_cfg(), {"2024-01-02": [(CODE, 0.9)]})
    s = filled(res)[-1]
    check("A-30 持有到期卖出", s.exit_reason == "hold_expired" and s.exec_date == "2024-01-11",
          (s.exit_reason, s.exec_date))

    res = run(FakeMarket(), make_cfg(), {DAYS[-1]: [(CODE, 0.9)]})
    t = res.trades[-1]
    check("A-11 末日意图过期", t.status == "expired" and t.qty is None and t.exec_date == "2024-01-12", t)

    small = make_cfg(capital_initial_cents=50_000, exit=ExitConfig(5, None, None))
    res = run(FakeMarket(), small, {"2024-01-02": [(CODE, 0.9)]})
    check("A-12 不足一手", res.trades[0].reject_reason == "below_min_lot", res.trades[0])

    sig = {DAYS[0]: [(CODE, 0.9), ("600002", 0.8)]}
    res = run(FakeMarket(), make_cfg(), sig)
    res = run(FakeMarket(prices_series({}, "600002")), make_cfg(sizing=SizingConfig("fixed_pct", 0.5, 1, 100)), sig)
    check("A-12 max_positions 满后不再尝试", res.days[0].n_signals == 2 and sum(1 for t in filled(res) if t.side == "buy") == 1,
          [(t.code, t.status) for t in res.trades])

    res = run(FakeMarket(board="star"), make_cfg(), {"2024-01-02": [(CODE, 0.9)]})
    check("A-12 板别不支持", res.trades[0].reject_reason == "board_not_supported")

    res = run(FakeMarket(), make_cfg(), {DAYS[0]: [(CODE, 0.9)], DAYS[1]: [(CODE, 0.9)]})
    check("A-33 已持仓同票新信号计重复", res.days[1].n_signals_dup == 1 and sum(1 for t in res.trades if t.side == "buy") == 1,
          [(r.date, r.n_signals_dup) for r in res.days])
    res = run(FakeMarket(), make_cfg(), {DAYS[0]: [(CODE, 0.9)]}, gate_blocked=True)
    check("A-34 阶段拦截不出意图", res.trades == [] and res.days[0].gate_blocked == 1)


def test_degraded_and_errors():
    """A-7/A-10：前收盘缺口、停牌冻结估值、日历降级；区间与 DQ 错误。"""
    p = prices_series({})
    miss = {(CODE, d) for d in DAYS[3:6]}          # 1/2 出信号，1/3 买入，1/5~1/9 停牌，1/10 复牌
    res = run(FakeMarket(p, missing=miss), make_cfg(exit=ExitConfig(9, None, None)), {DAYS[0]: [(CODE, 0.9)]})
    d = {r.date: r for r in res.days}
    check("A-7 停牌冻结估值", d[DAYS[3]].market_value_cents == 500_000 and "valuation_frozen" in d[DAYS[3]].degraded_reasons_json,
          (d[DAYS[3]].market_value_cents, d[DAYS[3]].degraded_reasons_json))
    check("A-7 前收盘缺口标注", "prev_close_gapped" in d[DAYS[6]].degraded_reasons_json, d[DAYS[6]].degraded_reasons_json)
    check("A-7 回测整体降级原因汇总", {"valuation_frozen", "prev_close_gapped"} <= set(res.degraded_reasons))

    res = run(FakeMarket(no_calendar=True), make_cfg(), {DAYS[1]: [(CODE, 0.9)]})
    check("A-10 日历缺失降级", res.degraded_reasons == ["calendar_missing"] and len(res.days) == len(DAYS))

    for bad, msg in [((DAYS[3], DAYS[1]), "bt_range_invalid"), ((DAYS[0], "2030-01-01"), "bt_range_after_data_as_of")]:
        try:
            engine.run_backtest(
                FakeMarket(), "bt-x", make_cfg(), SimpleNamespace(limit_pct_by_board=LIMIT_RULES),
                SimpleNamespace(exclude_st=False), bad[0], bad[1], stub_fees(), 20)
            raise AssertionError(f"应报错 {msg}")
        except EnvError as e:
            check(f"区间错误 {msg}", msg in str(e), e)
    try:
        engine.run_backtest(FakeMarket(), "bt-x", make_cfg(), SimpleNamespace(limit_pct_by_board=LIMIT_RULES),
                            SimpleNamespace(exclude_st=True), DAYS[0], DAYS[-1], stub_fees(), 20)
        raise AssertionError("应报 bt_st_history_unavailable")
    except EnvError as e:
        check("A-10 历史无 ST 时点", "bt_st_history_unavailable" in str(e), e)
    try:
        run(FakeMarket(), make_cfg(dq_min_bars_per_day=5), {})
        raise AssertionError("应报 DQ-1")
    except DataError as e:
        check("DQ-1 bar 数不足", "DQ-1" in str(e), e)
    m = FakeMarket()
    m.cross_section = lambda date, fields, **k: [{"market": "sh", "code": CODE, "open": None, "high": 1.0,
                                                  "low": 1.0, "close": 1.0}] * 2
    try:
        run(m, make_cfg(), {})
        raise AssertionError("应报 bar_null_price")
    except DataError as e:
        check("空价格扫描", "bar_null_price" in str(e), e)


def test_cost_incomplete_and_empty():
    """A-14 / A-15 / A-16。"""
    p = prices_series({"2024-01-04": (10.0, 11.0), "2024-01-05": (11.0, 11.0)})
    res = run(FakeMarket(p), make_cfg(), {DAYS[1]: [(CODE, 0.9)]}, fee=stub_fees(slippage=None))
    b, s = filled(res)
    check("A-14 缺失分量写 NULL", b.slippage_cents is None and s.slippage_cents is None)
    check("A-14 现金只扣已知项", res.days[-1].equity_cents == 1_048_714, res.days[-1].equity_cents)
    # 门禁 N22：引擎期完整性未知（None），权威判定在 CLI window_complete
    check("A-14 引擎不再预判完整性", res.cost_complete is None)
    m = compute_metrics(res.days, res.trades, 1_000_000, False)
    check("A-14 仅相对排序且费用只含已知项", m["relative_rank_only"] == 1 and m["total_fee_cents"] == 1286)

    res = run(FakeMarket(), make_cfg(), {})
    m = compute_metrics(res.days, res.trades, 1_000_000, True)
    check("A-15 空仓指标为 NULL", all(m[k] is None for k in ("win_rate", "avg_hold_days", "profit_factor", "avg_win_pct")))
    check("A-15 空仓收益为 0", m["total_return_pct"] == 0.0 and m["max_drawdown_pct"] is None)

    long_days = DAYS + ["2025-01-02", "2025-01-03"]
    saved = list(DAYS)
    DAYS[:] = long_days
    try:
        p = prices_series({"2024-01-04": (10.0, 11.0), "2025-01-02": (11.0, 12.0), "2025-01-03": (12.0, 12.0)})
        mk = FakeMarket(p)
        mk.data_as_of = "2025-12-31"
        res = run(mk, make_cfg(), {DAYS[1]: [(CODE, 0.9)], "2025-01-02": [(CODE, 0.9)]})
        m = compute_metrics(res.days, res.trades, 1_000_000, True)
        by_year = json.loads(m["by_year_json"])
        e = {r.date: r.equity_cents for r in res.days}
        check("A-16 分年收益=该年首末净值之比", by_year["2025"]["total_return_pct"] == round(e["2025-01-03"] / e["2024-01-12"] * 100 - 100, 4)
              and by_year["2024"]["total_return_pct"] == round(e["2024-01-12"] / 1_000_000 * 100 - 100, 4), by_year)
    finally:
        DAYS[:] = saved


def test_config_and_store(tmp):
    """A-31/A-32：配置缺字段与数值非法；bt_seq 占位、单事务落库、失败整批回滚。"""
    yml = os.path.join(tmp, "bt.yaml")
    good = """name: t
version: 1
combo_id: c1
selector_config: selector/universe.backtest.yaml
capital_initial_cents: 1000000
sizing: {mode: fixed_pct, position_pct: 0.5, max_positions: 5, lot_size: 100}
execution: {fill_price: next_open, max_order_amount_cents: 100, participation_max: 0.1, one_price_bar_unfillable: true}
exit: {hold_days_max: 3, stop_loss_pct: 0.05, take_profit_pct: null}
cost_profile: cost
dq: {min_bars_per_day: 100}
"""
    def load(text):
        with open(yml, "w", encoding="utf-8") as f:
            f.write(text)
        return load_backtest_config(yml, os.getcwd())
    cfg = load(good)
    check("A-31 配置加载", cfg.params_hash == load(good).params_hash and cfg.sizing.max_positions == 5)
    for text, err, key in [(good.replace("cost_profile: cost\n", ""), EnvError, "bt_config_missing:cost_profile"),
                           (good.replace("lot_size: 100", "lot_size: abc"), EnvError, "bt_config_invalid:sizing.lot_size"),
                           (good.replace("stop_loss_pct: 0.05", "stop_loss_pct: 0"), DataError, "invalid_param"),
                           (good.replace("one_price_bar_unfillable: true", "one_price_bar_unfillable: false"), DataError, "invalid_param"),
                           # 门禁21#15(M15)：类型错→Env(2)，值域错→Data(1)，分型不得混
                           (good.replace("stop_loss_pct: 0.05", 'stop_loss_pct: "5%"'), EnvError, "bt_config_invalid:exit.stop_loss_pct")]:
        try:
            load(text)
            raise AssertionError(f"应报错 {key}")
        except err as e:
            check(f"A-31/A-32 {key}", key in str(e), e)

    adb = os.path.join(tmp, "analytics.db")
    store = AnalyticsStore(adb, clock=lambda: "2026-01-01T00:00:00+00:00")
    check("A-32 bt_id 递增", [store.allocate_bt_id(DAYS[0], DAYS[-1]) for _ in range(2)] ==
          [f"bt-{DAYS[0]}-{DAYS[-1]}-0001", f"bt-{DAYS[0]}-{DAYS[-1]}-0002"])
    res = run(FakeMarket(), make_cfg(), {DAYS[1]: [(CODE, 0.9)]})
    m = compute_metrics(res.days, res.trades, 1_000_000, True)
    run_row = {"bt_id": "bt-t", "code_version": "a" * 40, "bt_params_hash": "p", "combo_id": "c1", "combo_hash": "c",
               "bt_universe_agg_hash": "u", "limit_rules_hash": "l", "cost_profile_hash": "f", "data_as_of": "2024-03-29",
               "start_date": DAYS[0], "end_date": DAYS[-1], "status": "ok", "degraded_reasons_json": "[]",
               "cost_complete": 1, "capital_initial_cents": 1_000_000, "capital_final_cents": 1, "started_at": "s",
               "finished_at": "f"}
    store.write_backtest_bundle(run_row, res.days, res.trades, m)
    conn = sqlite3.connect(adb)
    n = lambda t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
    check("A-32 四表落库", (n("bt_run"), n("bt_day"), n("bt_trade"), n("bt_metric")) == (1, len(res.days), len(res.trades), 1))
    bad = dict(run_row, bt_id="bt-t")
    try:
        store.write_backtest_bundle(bad, res.days, res.trades, m)      # 主键冲突
        raise AssertionError("应整批回滚")
    except Exception:
        pass
    conn.close()
    conn = sqlite3.connect(adb)
    check("A-32 失败整批回滚", conn.execute("SELECT COUNT(*) FROM bt_day").fetchone()[0] == len(res.days))
    conn.close()
    store.close()


_FAKE_COST_NAMES = ("cost", "cost.model", "cost.profile")


@contextlib.contextmanager
def _fake_cost(complete=True):
    """注入假 cost 包，退出时按原状还原 sys.modules（防跨用例/跨文件泄漏）。"""
    saved = {name: sys.modules.get(name) for name in _FAKE_COST_NAMES}
    cost, model, profile = types.ModuleType("cost"), types.ModuleType("cost.model"), types.ModuleType("cost.profile")
    cost._fake = True                    # 标记，供泄漏断言辨认
    data = {"commission": {"rate": 0.00025, "min_fee_cents": 500}, "stamp_tax": {"sell_rate": 0.0005},
            "transfer_fee": {"rate": 0.00001}, "slippage": {"mode": "none" if not complete else "fixed", "tiers": []}}
    model.compute_fees = lambda qty, price, side, p: stub_fees(0 if complete else None).fees_fn(qty, price, side, "")
    profile.load_profiles = lambda d: [("2020-01-01", "p", data, "sha-profile")]
    profile.select_profile = lambda profiles, d: profiles[-1]
    profile.cost_complete = lambda p: complete
    cost.model, cost.profile = model, profile
    for name, mod in (("cost", cost), ("cost.model", model), ("cost.profile", profile)):
        sys.modules[name] = mod
    try:
        yield
    finally:
        for name, mod in saved.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod


def test_cli_end_to_end(tmp):
    """A-8/A-9：真实行情库跑命令行，两次结果逐字节一致（排除 bt_id / 时间戳），改 1 根 bar 输出变。"""
    from test_pipeline import _signal_market, _weekdays_ending
    from test_run import RUN_DATE, _write_limit_rules
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
    import backtest as cli
    market_db = _signal_market(tmp)
    rules = _write_limit_rules(tmp)
    days = _weekdays_ending(RUN_DATE, 6)
    adb = os.path.join(tmp, "analytics.db")
    yml = os.path.join(tmp, "backtest.yaml")
    with open(yml, "w", encoding="utf-8") as f:
        f.write("name: e2e\nversion: 1\ncombo_id: trend_only\nselector_config: selector/universe.backtest.yaml\n"
                "capital_initial_cents: 1500000\nsizing: {mode: fixed_pct, position_pct: 0.2, max_positions: 5, lot_size: 100}\n"
                "execution: {fill_price: next_open, max_order_amount_cents: 1000000, participation_max: 0.1, one_price_bar_unfillable: true}\n"
                "exit: {hold_days_max: 3, stop_loss_pct: 0.05, take_profit_pct: null}\ncost_profile: cost\ndq: {min_bars_per_day: 100}\n")
    args = ["--market-db", market_db, "--analytics-db", adb, "--config", yml, "--start", days[0], "--end", days[-1],
            "--limit-rules", rules, "--code-version", "b" * 40]

    def go():
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(args)
        conn = sqlite3.connect(adb)
        # 只取最新一轮（同一库会累积多轮回测），按 bt_id 过滤
        latest = conn.execute("SELECT bt_id FROM bt_run ORDER BY rowid DESC LIMIT 1").fetchone()[0]

        def rows(sql):
            inner = sql.replace("SELECT ", "SELECT bt_id, ", 1)
            # 第 0 列 bt_id 只用于过滤，不参与比对
            return [r[1:] for r in conn.execute(f"SELECT * FROM ({inner}) WHERE bt_id=?", (latest,))]

        snap = (rows("SELECT date, cash_cents, market_value_cents, equity_cents, n_positions, n_signals, n_orders, n_fills, "
                      "n_rejected, n_signals_dup, phase, gate_blocked, inputs_hash, degraded_reasons_json FROM bt_day ORDER BY date"),
                rows("SELECT market, code, side, signal_date, exec_date, qty, price, status, reject_reason, signal_inputs_hash FROM bt_trade ORDER BY exec_date, market, code, side"),
                rows("SELECT total_return_pct, n_closed, total_fee_cents, relative_rank_only, by_year_json FROM bt_metric"))
        conn.close()
        return code, out.getvalue(), snap

    with _fake_cost(False):
        code, text, first = go()
    check("A-8 假 cost 不泄漏 sys.modules", not getattr(sys.modules.get("cost"), "_fake", False),
          sorted(m for m in _FAKE_COST_NAMES if m in sys.modules))
    line = json.loads(text.strip().splitlines()[-1])
    check("A-8 退出码 0", code == 0, code)
    check("A-14 首行固定文本", text.splitlines()[0] == cli.RANK_ONLY_LINE, text[:80])
    check("A-8 stdout 字段", set(line) >= {"bt_id", "start", "end", "n_days", "status", "cost_complete", "relative_rank_only",
                                          "capital_initial_cents", "capital_final_cents", "total_return_pct", "max_drawdown_pct",
                                          "n_closed", "win_rate", "degraded_reasons", "combo"}, sorted(line))
    check("A-8 组合统计", line["combo"]["combo_id"] == "trend_only" and line["combo"]["n_signals"] > 0, line["combo"])
    check("A-8 bt_id 形如 bt-起-止-序号", line["bt_id"] == f"bt-{days[0]}-{days[-1]}-0001", line["bt_id"])
    with _fake_cost(False):
        _, _, second = go()
        check("A-9 两次回测逐字节一致", first == second)
        conn = sqlite3.connect(market_db)
        conn.execute("UPDATE daily_kline SET close = close * 1.5 WHERE code = '600000' AND date = ?", (days[2],))
        conn.commit()
        conn.close()
        _, _, third = go()
        check("A-9 改 1 根 bar 输出变", first != third)


def test_H21_fallback_calendar_head():
    """门禁21#21：跨日历起点的部分覆盖必须用 daily_dates 补 head 段，否则 listed_days 少算。"""
    from core.backtest.engine import _FallbackCalendarReader

    class _M:
        def trading_days(self, s, e, as_of=None):
            return ["2024-12-02", "2024-12-03"]      # 日历只覆盖尾段
        def daily_dates(self, s, e, as_of=None):
            return [d for d in ("2008-09-19", "2008-09-22", "2024-12-02", "2024-12-03") if s <= d <= e]
    out = _FallbackCalendarReader(_M()).trading_days("2008-09-01", "2024-12-03")
    assert out[:2] == ["2008-09-19", "2008-09-22"] and out[-2:] == ["2024-12-02", "2024-12-03"], out
    # 无缺口时不重复注入
    out2 = _FallbackCalendarReader(_M()).trading_days("2024-12-01", "2024-12-03")
    assert out2 == ["2024-12-02", "2024-12-03"], out2
    # 全空仍回落 daily_dates
    class _E:
        def trading_days(self, s, e, as_of=None):
            return []
        def daily_dates(self, s, e, as_of=None):
            return ["2008-09-19"]
    assert _FallbackCalendarReader(_E()).trading_days("2008-09-01", "2008-09-30") == ["2008-09-19"]


def test_M19_recent_bars_prev_after_long_suspend():
    """门禁23#19：60 日窗内只有执行日一根（长期停牌复牌）必须回落全历史找前收。"""
    from types import SimpleNamespace as NS
    from core.backtest.engine import _prev_bar, _recent_bars
    class _M:
        def bars(self, m, c, s, e):
            if e >= "2025-06-02" and s <= "2025-06-02":
                if e >= "2024-12-01" or s <= "2024-12-01":   # 全历史窗含旧 bar
                    if s <= "2024-12-01" and e >= "2024-12-01":
                        return [NS(date="2024-12-01")]
                    return [NS(date="2024-12-01"), NS(date="2025-06-02")]
                return []
            return []
    bars = _recent_bars(_M(), "sh", "600000", "2025-06-02")
    assert _prev_bar(bars, "2025-06-02") is not None, bars   # 修复前：窗内仅执行日一根→None



def main():
    failures = 0
    for name, fn in sorted([(k, v) for k, v in globals().items() if k.startswith("test_")]):
        print(f"=== {name} ===")
        try:
            if "tmp" in fn.__code__.co_varnames[: fn.__code__.co_argcount]:
                with tempfile.TemporaryDirectory() as t:
                    fn(t)
            else:
                fn()
        except Exception as e:  # noqa: BLE001
            failures += 1
            import traceback
            traceback.print_exc()
            print(f"  FAIL {name}: {e}")
    if failures:
        print("FAIL")
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
