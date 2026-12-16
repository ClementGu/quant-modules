"""趋势突破模块（详设 v3.2.6 §3.4 / 协议 v2.8 §7.1）。"""

import hashlib

from core.context import Ctx
from core.module import ModuleBase, ModuleConfig
from core.signal import Signal, canonical_json, module_params_hash


def _clamp(x, lo=0.0, hi=1.0):
    return max(lo, min(hi, x))


def _sma(values, n):
    window = values[-n:]
    return sum(window) / len(window) if window else 0.0


def _inputs_hash(bars) -> str:
    payload = [(b.date, b.close, b.high, b.volume) for b in bars]
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


class Module(ModuleBase):
    """均线多头排列 + 近 k 日突破前 n 日高点 + 量能不缩，打分后按当日截面 pct_rank。"""

    def __init__(self, config: ModuleConfig):
        super().__init__(config)
        self.ma = list(config.params["ma"])
        self.breakout_n = int(config.params["breakout_n"])
        self.vol_ratio_min = float(config.params["vol_ratio_min"])
        self.max_pct_from_ma20 = float(config.params["max_pct_from_ma20"])
        # 门禁提示：与 dip 同口径的 init 守卫（C-v3.2.10-6），不让坏参数等到 run 时 ValueError/除零
        from core.errors import DataError
        if (not self.ma or any(isinstance(n, bool) or not isinstance(n, int) or n < 1 for n in self.ma)
                or sorted(set(self.ma)) != self.ma):
            raise DataError(f"invalid_param: ma 须为升序且不重复的正整数列表，got {self.ma!r}")
        if self.breakout_n < 1:
            raise DataError(f"invalid_param: breakout_n 须 >= 1，got {self.breakout_n!r}")
        if not self.vol_ratio_min >= 0:
            raise DataError(f"invalid_param: vol_ratio_min 须 >= 0，got {self.vol_ratio_min!r}")
        if not self.max_pct_from_ma20 > 0:
            raise DataError(f"invalid_param: max_pct_from_ma20 须 > 0，got {self.max_pct_from_ma20!r}")

    def run(self, ctx: Ctx) -> list[Signal]:
        warmup = self.config.warmup_days
        params_hash = module_params_hash(self.config.params)
        candidates = []  # (market, code, raw, reason, bars)

        # 按最大 lookback（warmup）从 trading_days 截尾加载，不拉 0001-01-01 全史（perf）
        days = ctx.market.trading_days("0001-01-01", ctx.date, as_of=ctx.as_of)
        start = days[-(warmup + 1)] if len(days) >= warmup + 1 else "0001-01-01"

        for market, code in ctx.universe:
            meta = ctx.market.meta(market, code)
            if meta is None or meta.board is None or meta.is_st is None:
                continue  # meta_missing_dropped（W-2）
            bars = ctx.market.bars(market, code, start, ctx.date, as_of=ctx.as_of)
            if len(bars) < warmup or (bars and bars[-1].date != ctx.date):
                continue  # warmup_skipped / 运行日无 bar
            closes = [b.close for b in bars]
            ma_vals = {n: _sma(closes, n) for n in self.ma}
            ma20 = ma_vals[20] if 20 in ma_vals else _sma(closes, 20)
            if ma20 == 0:
                continue
            # 多头排列：ma5 > ma10 > ma20 > ma60（按升序窗口严格递增）
            ordered = [ma_vals[n] for n in sorted(self.ma)]
            if not all(ordered[i] > ordered[i + 1] for i in range(len(ordered) - 1)):
                continue
            prev_high = max(b.high for b in bars[-(self.breakout_n + 1):-1])
            close = bars[-1].close
            if prev_high <= 0:
                continue
            vol_ma20 = sum(b.volume for b in bars[-20:]) / 20.0
            vol = bars[-1].volume
            if vol_ma20 <= 0:
                continue
            vol_ratio = vol / vol_ma20
            # 突破 + 量能不缩 + 不过度偏离 ma20
            if close <= prev_high:
                continue
            if vol_ratio < self.vol_ratio_min:
                continue
            if (close - ma20) / ma20 > self.max_pct_from_ma20:
                continue
            strength = _clamp((ma_vals[min(self.ma)] - ma20) / ma20 / 0.05)
            breakout = _clamp((close / prev_high - 1.0) / 0.03)
            volume = _clamp(vol_ratio / 1.5)
            raw = 0.4 * strength + 0.3 * breakout + 0.3 * volume
            candidates.append((market, code, raw, bars))

        if not candidates:
            return []
        raw_scores = [c[2] for c in candidates]
        out = []
        for market, code, raw, bars in candidates:
            norm = sum(1 for x in raw_scores if x <= raw) / len(raw_scores)
            out.append(Signal(
                market=market, code=code, date=ctx.date,
                direction="long", score=norm, confidence=_clamp(raw),
                reason="trend breakout", module_id="trend",
                params_hash=params_hash, ttl_days=1, tags=[],
                as_of=ctx.date, inputs_hash=_inputs_hash(bars),
                trace=[{"module_id": "trend", "raw_score": raw, "norm_score": norm,
                        "weight": 1.0, "contribution": norm}],
            ))
        return out
