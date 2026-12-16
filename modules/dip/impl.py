"""强势回踩低吸模块（详设 v3.2.6 §3.4 / 协议 v2.8 §7.2）。"""

import hashlib

from core.context import Ctx
from core.errors import DataError
from core.module import ModuleBase, ModuleConfig
from core.signal import Signal, canonical_json, module_params_hash


def _clamp(x, lo=0.0, hi=1.0):
    return max(lo, min(hi, x))


def _inputs_hash(bars) -> str:
    payload = [(b.date, b.close, b.high, b.volume) for b in bars]
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


class Module(ModuleBase):
    """20 日内涨幅 ≥ rise_min 后回撤到 band 内且缩量。"""

    def __init__(self, config: ModuleConfig):
        super().__init__(config)
        self.rise_min = float(config.params["rise_min"])
        self.band_lo, self.band_hi = [float(x) for x in config.params["pullback_band"]]
        if self.band_lo >= self.band_hi:
            raise DataError(f"invalid_param: pullback_band 须 band_lo < band_hi，got {config.params['pullback_band']}")
        self.vol_ratio_max = float(config.params["vol_ratio_max"])
        self.ma_ref = int(config.params["ma_ref"])
        # 门禁提示：vol_ratio_max 作除数（shrink）、ma_ref 作 vol_ma 除数，0/负值会产生 ZeroDivisionError 或负量比
        if not self.vol_ratio_max > 0:
            raise DataError(f"invalid_param: vol_ratio_max 须 > 0，got {self.vol_ratio_max!r}")
        if self.ma_ref < 1:
            raise DataError(f"invalid_param: ma_ref 须 >= 1，got {self.ma_ref!r}")
        self.band_mid = (self.band_lo + self.band_hi) / 2.0
        self.band_half = (self.band_hi - self.band_lo) / 2.0

    def run(self, ctx: Ctx) -> list[Signal]:
        warmup = self.config.warmup_days
        params_hash = module_params_hash(self.config.params)
        candidates = []

        # 按最大 lookback（warmup）从 trading_days 截尾加载，不拉 0001-01-01 全史（perf）
        days = ctx.market.trading_days("0001-01-01", ctx.date, as_of=ctx.as_of)
        start = days[-(warmup + 1)] if len(days) >= warmup + 1 else "0001-01-01"

        for market, code in ctx.universe:
            meta = ctx.market.meta(market, code)
            if meta is None or meta.board is None or meta.is_st is None:
                continue
            bars = ctx.market.bars(market, code, start, ctx.date, as_of=ctx.as_of)
            if len(bars) < warmup or (bars and bars[-1].date != ctx.date):
                continue
            window = bars[-warmup:]
            base = window[0].close
            peak = max(b.close for b in window)
            if base <= 0 or peak <= 0:
                continue
            rise = peak / base - 1.0
            if rise < self.rise_min:
                continue
            close = bars[-1].close
            drawdown = (peak - close) / peak
            if drawdown < self.band_lo or drawdown > self.band_hi:
                continue
            # 分母 = 实际参与均线的 bar 数（窗口不足 ma_ref 时分子只加得到 len(ref) 根，分母不能仍用 ma_ref）
            ref = bars[-self.ma_ref:]
            vol_ma = sum(b.volume for b in ref) / float(len(ref))
            vol = bars[-1].volume
            if vol_ma <= 0:
                continue
            vol_ratio = vol / vol_ma
            if vol_ratio > self.vol_ratio_max:
                continue
            fit = _clamp(1.0 - abs(drawdown - self.band_mid) / self.band_half)
            shrink = _clamp((self.vol_ratio_max - vol_ratio) / self.vol_ratio_max)
            raw = 0.5 * fit + 0.5 * shrink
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
                reason="dip pullback", module_id="dip",
                params_hash=params_hash, ttl_days=1, tags=[],
                as_of=ctx.date, inputs_hash=_inputs_hash(bars),
                trace=[{"module_id": "dip", "raw_score": raw, "norm_score": norm,
                        "weight": 1.0, "contribution": norm}],
            ))
        return out
