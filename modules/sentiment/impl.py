"""情绪周期模块（详设 v3.2.6 §3.4 / 协议 v2.8 §7.3）。"""

import hashlib
from dataclasses import dataclass

from core.context import Ctx
from core.limit_rules import resolve_limit_pct
from core.signal import canonical_json

# §7.3 五原始量。limit_down 按设计计入统计（与 limit_up 同源），但无任何阶段规则消费它，
# 故仅作计算留痕、不参与五阶段判定。
QUANTITIES = ("limit_up", "limit_down", "max_board", "zhaban", "advance")


@dataclass
class SentimentResult:
    phase: str           # cold|normal|ferment|climax|recede
    inputs_hash: str
    thresholds_json: str


def _sma_series(values, n):
    """n 日 SMA；首几项用可得窗口均值（§7.3「首两日不足 3 根用可得窗口的均值」）。"""
    out = []
    for i in range(len(values)):
        window = values[max(0, i - n + 1):i + 1]
        out.append(sum(window) / len(window) if window else 0.0)
    return out


def _pct_rank(value, window):
    if not window:
        return 0.0
    return sum(1 for x in window if x <= value) / len(window)


class Module:
    """市场情绪周期：5 原始量 → 3 日 SMA → 20 日分位 → 五阶段优先级判定。

    只产 phase（唯一落点 sig_phase），不产个股 Signal。
    """

    def __init__(self, config):
        self.config = config
        self.p = config.params
        # C-v3.2.9-3：thresholds.smooth/pct_window 是 params_schema 顶层的投影，
        # 单一真相源 = params_schema，覆盖已在 load_module_yaml 完成（thresholds_json 落最终值）；
        # 此处不再做一致性校验，两处显式写死但不等由 selfcheck 静态扫描（thresholds_param_conflict）拦截。

    def _limit_pct(self, rules, board, is_st, date, realtime):
        if not realtime and board == "main":
            # 历史回溯：主板票按非 ST 档 10% 近似（limit_pct_st_approximated）
            return 0.10
        # 门禁提示（perf）：本函数在 日×票 双重循环（~23 天 × 3000+ 票）内调用，
        # 而 resolve_limit_pct 每次都重建并排序候选列表——按 (规则集, board, is_st, date) 记忆化。
        # rules 加载后不变（run 内只读），结果纯函数于键，缓存安全；规则集对象变化即整体失效。
        if getattr(self, "_lp_rules_id", None) != id(rules):
            self._lp_rules_id = id(rules)
            self._limit_pct_cache = {}
        key = (board, bool(is_st), date)
        if key not in self._limit_pct_cache:
            self._limit_pct_cache[key] = resolve_limit_pct(rules, board, is_st, date)
        return self._limit_pct_cache[key]

    def _streak(self, bars, idx, rules, realtime, tolerance, meta):
        streak = 0
        j = idx
        while j >= 1:
            b = bars[j]
            prev = bars[j - 1]
            lp = self._limit_pct(rules, meta.board, meta.is_st, b.date, realtime)
            if b.close >= prev.close * (1.0 + lp) * (1.0 - tolerance):
                streak += 1
                j -= 1
            else:
                break
        return streak

    def _day_quantities(self, d, metas, bars_by_code, index_by_code, rules, realtime, tolerance, ctx):
        limit_up = 0
        limit_down = 0
        max_board = 0
        sealed = 0
        touched = 0
        adv = 0
        total = 0
        tol_affected = False
        for (market, code), meta in metas.items():
            bars = bars_by_code[(market, code)]
            idx = index_by_code[(market, code)].get(d)
            if idx is None or idx == 0:
                continue
            b = bars[idx]
            prev = bars[idx - 1]
            total += 1
            lp = self._limit_pct(rules, meta.board, meta.is_st, d, realtime)
            up_thr = prev.close * (1.0 + lp) * (1.0 - tolerance)
            up_exact = prev.close * (1.0 + lp)
            down_thr = prev.close * (1.0 - lp) * (1.0 + tolerance)
            down_exact = prev.close * (1.0 - lp)
            if b.close >= up_thr:
                limit_up += 1
                sealed += 1
            elif b.high >= up_thr:
                touched += 1
            if b.close <= down_thr:
                limit_down += 1
            if b.close > prev.close:
                adv += 1
            # 除权嫌疑：close 落在容差灰区（容差实际改变了分类）
            if up_thr <= b.close < up_exact or down_exact < b.close <= down_thr:
                tol_affected = True
            streak = self._streak(bars, idx, rules, realtime, tolerance, meta)
            if streak > max_board:
                max_board = streak

        zhaban_rate = touched / (sealed + touched) if (sealed + touched) > 0 else 0.0
        # 仅当无任何有效数据（total==0）才无法计算炸板率并降级；sealed+touched==0 但 total>0 是合法 0 值
        if total == 0:
            ctx.mark_degraded("zhaban_unavailable")
        if tol_affected:
            ctx.mark_degraded("unadjusted_warning")
        advance_ratio = adv / total if total > 0 else 0.0
        return {
            "limit_up": limit_up,
            "limit_down": limit_down,
            "max_board": max_board,
            "zhaban": zhaban_rate,
            "advance": advance_ratio,
        }

    def _determine_stage(self, i, smooth_q, pct_window, thresholds, prev_stage, pct_ready=True):
        sr = thresholds["stage_rules"]
        lu = smooth_q["limit_up"]
        adv = smooth_q["advance"]
        zh = smooth_q["zhaban"][i]
        mb = smooth_q["max_board"][i]

        # 门禁提示（medium）：窗口不足 pct_window 根时分位无统计意义（i==0 时单元素窗口 pct_rank 恒 1.0
        # → climax 假命中）。窗口不满 → 三条依赖分位的规则（climax/ferment/cold）一律不判，只余 recede/normal。
        lu_win = lu[max(0, i - pct_window + 1):i + 1]
        adv_win = adv[max(0, i - pct_window + 1):i + 1]
        full = pct_ready and len(lu_win) >= pct_window and len(adv_win) >= pct_window
        lu_pct = _pct_rank(lu[i], lu_win) if full else None
        adv_pct = _pct_rank(adv[i], adv_win) if full else None

        # 1. climax
        if (full and lu_pct >= sr["climax"]["limit_up_pct_rank_min"]
                and zh >= sr["climax"]["zhaban_rate_min"]
                and adv_pct >= sr["climax"]["advance_pct_rank_min"]):
            return "climax"
        # 2. recede
        r = sr["recede"]
        if prev_stage in r["prev_stage_in"]:
            if i >= 1 and lu[i - 1] > 0:
                drop = (lu[i - 1] - lu[i]) / lu[i - 1]
                if drop >= r["limit_up_drop_ratio"] and zh >= r["zhaban_rate_min"]:
                    return "recede"
        # 3. ferment
        if (full and lu_pct >= sr["ferment"]["limit_up_pct_rank_min"]
                and mb >= sr["ferment"]["max_board_min"]
                and adv_pct >= sr["ferment"]["advance_pct_rank_min"]):
            return "ferment"
        # 4. cold
        if (full and lu_pct <= sr["cold"]["limit_up_pct_rank_max"]
                and adv_pct <= sr["cold"]["advance_pct_rank_max"]):
            return "cold"
        # 5. normal（default）
        return "normal"

    def _inputs_hash(self, ctx) -> str:
        payload = {
            "universe": sorted(f"{m}:{c}" for m, c in ctx.universe),
            "date": ctx.date,
            "as_of": ctx.as_of,
            "data_as_of": ctx.market.data_as_of,
        }
        return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()

    def run(self, ctx: Ctx) -> SentimentResult:
        p = self.p
        smooth = int(p["smooth"])
        pct_window = int(p["pct_window"])
        tolerance = float(p["limit_tolerance"])
        thresholds = p["thresholds"]
        rules = ctx.params.get("limit_pct_by_board") or []
        realtime = (ctx.as_of is None) or (ctx.as_of == ctx.market.data_as_of)

        days = ctx.market.trading_days("0001-01-01", ctx.date, as_of=ctx.as_of)
        need = pct_window + smooth
        window_days = days[-need:]  # 不足 need 根时自然全取（原 `if len(days) >= smooth` 两分支等价，属无操作分支）
        # 首日 prev_close 需要多取 window_days[0] 的前一交易日作为 lookback，避免首日 idx==0 被跳过 → 恒 0
        if len(days) > len(window_days):
            lookback_start = days[len(days) - len(window_days) - 1]
        else:
            lookback_start = window_days[0] if window_days else "0001-01-01"

        metas = {}
        bars_by_code = {}
        index_by_code = {}
        for market, code in ctx.universe:
            meta = ctx.market.meta(market, code)
            if meta is None or meta.board is None or meta.is_st is None:
                continue
            metas[(market, code)] = meta
            bars = ctx.market.bars(market, code, lookback_start, ctx.date, as_of=ctx.as_of)
            bars_by_code[(market, code)] = bars
            index_by_code[(market, code)] = {b.date: i for i, b in enumerate(bars)}

        if not realtime and any(m.board == "main" for m in metas.values()):
            ctx.mark_degraded("limit_pct_st_approximated")

        quantities = {q: [] for q in QUANTITIES}
        for d in window_days:
            q = self._day_quantities(d, metas, bars_by_code, index_by_code, rules, realtime, tolerance, ctx)
            for k in QUANTITIES:
                quantities[k].append(q[k])

        smooth_q = {k: _sma_series(v, smooth) for k, v in quantities.items()}

        # 分位窗口是否满 pct_window 根（统计前提）；不满 → 显式降级，不静默用短窗口分位
        pct_ready = len(window_days) >= pct_window
        if window_days and not pct_ready:
            ctx.mark_degraded("pct_window_insufficient")

        stages = []
        for i in range(len(window_days)):
            prev = stages[i - 1] if i > 0 else None
            stages.append(self._determine_stage(i, smooth_q, pct_window, thresholds, prev, pct_ready))

        phase = stages[-1] if stages else "normal"
        return SentimentResult(
            phase=phase,
            inputs_hash=self._inputs_hash(ctx),
            thresholds_json=canonical_json(thresholds),
        )
