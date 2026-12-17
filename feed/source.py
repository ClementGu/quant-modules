"""FeedSource 协议与假源实现（第4单 v2.1 §6.3 / 06 §3.1）。

真实源的适配器不在本单（Q7 裁定：契约+假源先行，凭据运行时注入不落盘）。
FakeSource 供路由/降级/冲突全链路测试——脚本化行为：失败序列、探活、行数、配额。
"""

from dataclasses import dataclass, field

from core.context import Bar


class FeedSource:
    """协议（鸭子类型，与 §6.3 逐字段一致）。真实/假源共同实现。"""

    def capabilities(self) -> dict:
        """{freq_support: [..], fields: [..], symbols: [...]|None(不限), license: {..}}"""
        raise NotImplementedError

    def fetch(self, symbols, start, end, freq) -> list:
        """返回 list[Bar]（core.context.Bar 复用，date 承载 bar 时间戳串）。"""
        raise NotImplementedError

    def health(self) -> dict:
        """{ok: bool, latency_ms: int, quota_left: int|None}"""
        raise NotImplementedError

    def cost_hint(self) -> dict:
        """{unit_price: float|None, month_cap: float|None}"""
        raise NotImplementedError


@dataclass
class FakeSource(FeedSource):
    """可编程假源。

    - fail_seq: 逐次 fetch 的失败注入（"429"/"timeout"/"missing_field"/
      "rowcount"/"symbol_uncovered"/"quota"，None=成功）；序列耗尽后恒成功。
    - health_seq: 逐次 health 的 ok 值（耗尽后恒 True）。
    - bars_fn(symbols, start, end, freq) -> list[Bar]：自定义行；默认按
      self.bar_ts_list × symbols 造合法非负 OHLCV 行。
    """

    provider: str
    freq_support: tuple = ("1min",)
    symbols: tuple = ()                      # 空 = 不限
    license: dict = field(default_factory=lambda: {"no_redistribute": False, "no_raw_display": False})
    bar_ts_list: tuple = ()                  # 例 ("2026-12-17T09:31:00", ...)
    price: float = 10.0
    volume: int = 100
    amount_cents: int = 100000
    fail_seq: list = field(default_factory=list)
    health_seq: list = field(default_factory=list)
    quota_left: int = 10 ** 9
    bars_fn: object = None            # 门禁 P27：兑现 docstring 承诺——自定义行注入（fetch 读取）
    fetch_calls: int = 0
    _health_calls: int = 0

    # -- 协议实现 --------------------------------------------------------

    def capabilities(self) -> dict:
        return {
            "freq_support": list(self.freq_support),
            "fields": ["ts", "open", "high", "low", "close", "volume", "amount"],
            "symbols": list(self.symbols) if self.symbols else None,
            "license": dict(self.license),
        }

    def fetch(self, symbols, start, end, freq) -> list:
        mode = self.fail_seq[self.fetch_calls] if self.fetch_calls < len(self.fail_seq) else None
        self.fetch_calls += 1
        if mode == "429":
            raise FeedUnavailable(f"{self.provider}: HTTP 429")
        if mode == "timeout":
            raise FeedTimeout(f"{self.provider}: timeout")
        if mode == "missing_field":
            # 返回缺 field_map 键的行（构造畸形：close 缺失 → 用 None 表达）
            out = []
            for ts in self.bar_ts_list:
                for sym in symbols:
                    out.append(Bar(market=sym[0], code=sym[1], date=ts, open=self.price,
                                   high=self.price, low=self.price, close=None,
                                   volume=self.volume, amount_cents=self.amount_cents))
            return out
        if mode == "symbol_uncovered":
            raise FeedUnavailable(f"{self.provider}: 标的不在 capabilities().symbols")
        if mode == "quota":
            raise FeedQuota(f"{self.provider}: quota_exhausted")
        if mode == "rowcount":
            # F8 负例注入：只回请求 symbols 的第一个（其余标的整只缺失），
            # 触发 router 的「标的未覆盖」失败判定 → 降级，而非静默少票。
            s0 = symbols[0]
            return [Bar(market=s0[0], code=s0[1], date=ts, open=self.price, high=self.price,
                        low=self.price, close=self.price, volume=self.volume,
                        amount_cents=self.amount_cents)
                    for ts in self.bar_ts_list]
        if mode is not None:
            raise FeedUnavailable(f"{self.provider}: 未知注入 {mode!r}")
        if self.bars_fn is not None:
            return self.bars_fn(symbols, start, end, freq)
        # 行数校验：symbols × len(bar_ts_list) 齐
        out = []
        for ts in self.bar_ts_list:
            for sym in symbols:
                out.append(Bar(market=sym[0], code=sym[1], date=ts,
                               open=self.price, high=self.price, low=self.price,
                               close=self.price, volume=self.volume,
                               amount_cents=self.amount_cents))
        return out

    def health(self) -> dict:
        ok = self.health_seq[self._health_calls] if self._health_calls < len(self.health_seq) else True
        self._health_calls += 1
        return {"ok": bool(ok), "latency_ms": 1, "quota_left": self.quota_left}

    def cost_hint(self) -> dict:
        return {"unit_price": None, "month_cap": None}


class FeedError(Exception):
    """源侧错误基类；router 统一按失败判定处理。"""


class FeedUnavailable(FeedError):
    """HTTP 429 / 标的未覆盖 / 其它不可用。"""


class FeedTimeout(FeedError):
    """超时。"""


class FeedQuota(FeedError):
    """quota_exhausted。"""
