"""selector 声明式筛选执行（详设 v3.2.2 §4.3）。"""

import hashlib
from bisect import bisect_left
from dataclasses import dataclass

from core.context import ATTR_SCHEMA_VERSION
from core.errors import EnvError
from selector.config import SelectorConfig, canonical_yaml

# counts 口径：total/passed + 6 过滤键 + 1 观察键（§4.3）
_COUNT_KEYS = (
    "total", "passed",
    "filtered_kind", "filtered_board", "filtered_st",
    "filtered_listed", "filtered_listed_missing", "filtered_no_bar",
    "observed_zero_volume",
)


@dataclass
class UniverseResult:
    pool: list[tuple[str, str]]
    rules_hash: str
    data_as_of: str
    pool_hash: str
    counts: dict


def compute_rules_hash(cfg: SelectorConfig, data_as_of: str) -> str:
    """§4.2：rules_hash = sha256(canonical_yaml(cfg) + "\n" + ATTR_SCHEMA_VERSION + "\n" + data_as_of)。"""
    raw = canonical_yaml(cfg) + "\n" + ATTR_SCHEMA_VERSION + "\n" + data_as_of
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def compute_pool_hash(pool) -> str:
    """§4.3：pool_hash = sha256("\n".join(sorted(f"{m}:{c}" for m,c in pool)))。"""
    raw = "\n".join(sorted(f"{m}:{c}" for m, c in pool))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def apply_selector(ctx, cfg: SelectorConfig) -> UniverseResult:
    """按 §4.3 顺序执行声明式筛选；board/kind 只来自 cfg（engine 零硬编码）。"""
    market = ctx.market
    as_of = ctx.as_of

    # 1. 全量属性（as_of 只做合法性校验，不做行过滤；返回当前快照）
    attrs = market.universe_attributes(as_of=as_of)
    data_as_of = market.data_as_of
    total = len(attrs)
    if total == 0:
        raise EnvError("universe_attributes 返回 0 行（数据源空）")

    # 实时 vs 历史：as_of=None 视为实时（= data_as_of）
    realtime = (as_of is None) or (as_of == data_as_of)
    if not realtime:
        # 历史 as_of + exclude_st=true → exit 2 st_history_unavailable（§4.3 PIT）
        if cfg.exclude_st:
            raise EnvError("st_history_unavailable")
        # 历史 as_of + backtest 变体（exclude_st=false）→ 正常跑 + 两条降级（§4.3 PIT）
        ctx.mark_degraded("st_history_unavailable")
        ctx.mark_degraded("status_history_unavailable")

    run_day = data_as_of if as_of is None else as_of

    # §4.3 步骤 6 守卫：运行日必须是交易日；否则 fail-closed，不得静默空池（千问 P2-3）
    if not market.trading_days(run_day, run_day, as_of=as_of):
        if not market.trading_days("0000-00-00", "9999-99-99", as_of=data_as_of):
            raise EnvError("trade_calendar_empty: trade_calendar 无任何交易日")
        # 日历不覆盖历史段（数据层 trade_calendar 自 2024-12 起）时，与
        # engine.resolve_calendar 同法回落 daily_dates：当日有真实 bar 即视为交易日。
        # 否则 V25「回测支持起点 2008-09-19」的历史窗口会被误杀。两者皆空才判非交易日。
        if not market.daily_dates(run_day, run_day):
            raise EnvError(f"as_of_not_trading_day: {run_day} 不是交易日")

    counts = {k: 0 for k in _COUNT_KEYS}
    counts["total"] = total

    # N+1 消解（OCR medium）：一次取全量交易日 + 一次取运行日截面，逐项结果不变
    all_days = None
    if cfg.listed_days_min > 0:
        non_null_lds = [a.list_date for a in attrs if a.list_date is not None]
        min_ld = min(non_null_lds) if non_null_lds else None
        if min_ld is not None:
            # 门禁23#8（low，L8）：ctx.cache（TradingDaysCache）非空即消费——全量日历
            # 拉一次后切片，消除逐 run 的全量查询；直连与缓存语义等价见 RunCache 注记。
            _td = getattr(ctx, "cache", None) or market
            all_days = [str(x)[:10] for x in _td.trading_days(min_ld, run_day, as_of=as_of)]
            if not all_days:
                # 门禁#3/#9（high）：日历不覆盖历史段时，listed_days 计数与守卫必须
                # 同源回落 daily_dates——只放宽守卫不改计数，历史日 pool 会全空。
                all_days = [str(x)[:10] for x in market.daily_dates(min_ld, run_day, as_of=as_of)]
            elif all_days[0] > str(min_ld)[:10]:
                # 门禁23#20（medium，M20）：跨日历起点时底层返回被截断的尾段，
                # head 必须用 daily_dates 补齐（同 engine._FallbackCalendarReader），
                # 否则老票上市天数按覆盖段计、整池 filtered_listed。
                import datetime as _dtm
                _h_end = (_dtm.date.fromisoformat(all_days[0]) - _dtm.timedelta(days=1)).isoformat()
                _head = {str(x)[:10] for x in market.daily_dates(min_ld, _h_end, as_of=as_of)
                         if str(x)[:10] < all_days[0]}
                if _head:
                    all_days = sorted(_head | set(all_days))
    bar_map = None
    if cfg.exclude_suspended:
        rows = market.cross_section(run_day, ["market", "code", "volume"], as_of=as_of)
        bar_map = {(r["market"], r["code"]): r["volume"] for r in rows}

    pool = []
    for a in attrs:
        # 2. kind
        if a.kind not in cfg.kinds:
            counts["filtered_kind"] += 1
            continue
        # 3. board
        if a.board not in cfg.boards:
            counts["filtered_board"] += 1
            continue
        # 4. exclude_st（仅实时命中；历史 exclude_st=true 已在上方 exit 2）
        if cfg.exclude_st and a.is_st == 1:
            counts["filtered_st"] += 1
            continue
        # 5. listed_days_min
        if cfg.listed_days_min > 0:
            if a.list_date is None:
                counts["filtered_listed_missing"] += 1
                continue
            days = len(all_days) - bisect_left(all_days, a.list_date)
            if days < cfg.listed_days_min:
                counts["filtered_listed"] += 1
                continue
        # 6. exclude_suspended：运行日无 bar 是唯一停牌判据（status 退出筛选路径）
        if cfg.exclude_suspended:
            key = (a.market, a.code)
            if key not in bar_map:
                counts["filtered_no_bar"] += 1
                continue
            # 6.5 观察不剔除：运行日有 bar 但 volume==0（amount_cents==0 不设观察键）；
            # volume=NULL 自然留池（与旧 bars()[0].volume==0 语义一致，不误计 no_bar）
            if bar_map[key] == 0:
                counts["observed_zero_volume"] += 1
        pool.append((a.market, a.code))

    pool.sort()
    counts["passed"] = len(pool)

    return UniverseResult(
        pool=pool,
        rules_hash=compute_rules_hash(cfg, data_as_of),
        data_as_of=data_as_of,
        pool_hash=compute_pool_hash(pool),
        counts=counts,
    )
