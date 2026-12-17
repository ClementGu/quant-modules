"""FeedRouter：路由/降级/冲突/留痕（第4单 v2.1 §6.3~§6.5）。

状态机（§6.4 钉死）：
    PRIMARY ──失败──► SECONDARY ──失败──► DEGRADED
    任一源连续 degrade.fail_threshold 次失败 ──► 该源 COOLING
    （冷却 cooling_base_min 起指数退避，上限 cooling_max_min）
    COOLING ──health() 探活成功──► 回优先级序列 + feed_degraded(reason=recovered)
规则：
- 冲突（§6.4/V17）：两源同 bar 值 `|a−b|/((a+b)/2) > conflict_tolerance_pct`
  → 取 priority 最小源的值，写 feed_conflict，degraded_reasons += feed_conflict；
  **禁止取平均、禁止跨源拼接**；字段域限非负（A 式前提，§6.5 列注释）。
- 全源不可用且无降级可用 → EnvError(2) feed_unavailable（§8）。
- feed_snapshot/feed_degraded/feed_conflict 只由本模块（经 sink）写；
  no_redistribute 源不落原始 bar（uri=NULL，仅 hash/rows/manifest）。
"""

from dataclasses import dataclass, field

from core.context import Bar
from core.errors import EnvError
from core.signal import canonical_json
from feed.source import FeedError

import hashlib
import re

_LEVELS = ("PRIMARY", "SECONDARY", "DEGRADED", "COOLING", "RECOVERED")
_COMPARE_FIELDS = ("open", "high", "low", "close", "volume", "amount_cents")
_HASH_STRIP = ("uri", "source")   # snapshot hash 去敏感/非数据字段
_BAR_KEYS = ("market", "code", "date", "open", "high", "low", "close", "volume", "amount_cents")
_DATE_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}")


@dataclass(frozen=True)
class FeedResult:
    bars: list
    source: str
    state: str           # PRIMARY | SECONDARY | DEGRADED | COOLING
    degraded_reasons: list
    snapshot_hash: str


def _diff_pct_mid(a, b):
    """中点对称相对差（V17）：|a−b|/((a+b)/2)。

    前提：a,b 非负（比较字段域，§6.5 注释）。a==b → 0.0；
    a==b==0 → 0.0 且不算冲突；单边 0 → 有定义（=2.0），照常判定。
    """
    if a == b:
        return 0.0
    denom = (a + b) / 2.0
    return abs(a - b) / denom


def _bar_key(bar):
    return (bar.market, bar.code, str(bar.date))


def _bars_hash(bars):
    payload = [
        {k: getattr(b, k) for k in _BAR_KEYS if k not in _HASH_STRIP and getattr(b, k, None) is not None}
        for b in bars
    ]
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _as_of_of(bars, fallback):
    if bars:
        m = _DATE_PREFIX.match(str(max(str(b.date) for b in bars)))
        if m:
            return m.group(0)
    return fallback


class FeedRouter:
    def __init__(self, cfg: dict, sources: dict, clock, sink, feed_name: str = None):
        """cfg: load_config 的产物；sources: {provider: FeedSource}；
        clock: callable()->ISO串；sink: FeedSink 实现；feed_name 缺省取唯一 feed。
        """
        self._clock = clock
        self._sink = sink
        feeds = cfg["feeds"]
        if feed_name is None:
            if len(feeds) != 1:
                raise EnvError("feed_unavailable: 未指定 feed_name 且配置含多个 feed")
            feed_name = feeds[0]["feed"]
        entry = next((f for f in feeds if f["feed"] == feed_name), None)
        if entry is None:
            raise EnvError(f"feed_config_invalid:feeds feed 不存在: {feed_name!r}")
        self.feed_name = feed_name
        self._sources = {s["provider"]: s for s in entry["sources"]}
        self._order = sorted(entry["sources"], key=lambda s: s["priority"])
        for p in self._sources:
            if p not in sources:
                raise EnvError(f"feed_unavailable: feed {feed_name} 的源未注册 provider={p}")
        self._impl = sources
        dg = cfg["degrade"]
        self._fail_threshold = dg["fail_threshold"]
        self._cool_base_s = dg["cooling_base_min"] * 60
        self._cool_max_s = dg["cooling_max_min"] * 60
        self._tol = dg["conflict_tolerance_pct"]
        # 运行态（进程内；DB 只留痕事件）
        self._fails = {p: 0 for p in self._sources}
        self._cooling = {}            # provider -> (until_ts_epoch, backoff_s)
        self._state = "PRIMARY"

    # -- 时钟辅助：clock() 可为 ISO 串或 epoch 数（测试可注入） ----------

    def _now_epoch(self):
        v = self._clock()
        if isinstance(v, (int, float)):
            return float(v)
        from datetime import datetime
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()

    def _now_iso(self):
        return self._iso_of(self._clock())

    def _iso_of(self, v):
        if isinstance(v, (int, float)):
            from datetime import datetime, timezone
            return datetime.fromtimestamp(float(v), timezone.utc).strftime("%Y-%m-%d")
        return str(v)

    def _health_ok(self, provider):
        try:
            h = self._impl[provider].health()
        except Exception:
            return False
        return bool(h.get("ok")) and (h.get("quota_left") is None or h.get("quota_left", 0) > 0)

    def _mark_fail(self, provider, now):
        self._fails[provider] = self._fails.get(provider, 0) + 1
        if self._fails[provider] >= self._fail_threshold:
            prev = self._cooling.get(provider)
            backoff = self._cool_base_s if prev is None else min(prev[1] * 2, self._cool_max_s)
            self._cooling[provider] = (now + backoff, backoff)
            self._fails[provider] = 0
            self._record_degraded("COOLING", f"fail_streak>={self._fail_threshold}", provider, None)

    def _mark_success(self, provider):
        self._fails[provider] = 0

    def _available(self, provider, now):
        c = self._cooling.get(provider)
        if c is None:
            return True
        if now >= c[0]:
            if self._health_ok(provider):
                del self._cooling[provider]
                self._record_degraded("RECOVERED", "health_probe_ok", provider, provider)
                return True
            backoff = min(c[1] * 2, self._cool_max_s)
            self._cooling[provider] = (now + backoff, backoff)
        return False

    def _record_degraded(self, level, reason, from_source, to_source, recovered_at=None):
        # F6：一次采样 clock() 同时派生 as_of 与 occurred_at。注入跨日时钟时，
        # 修复前两次 clock() 会把事件两半钉到不同 as_of 日（实测 12-17/12-18）。
        t = self._clock()
        as_of = self._iso_of(t)[:10]
        self._sink.write_degraded(self.feed_name, as_of, level, reason,
                                  from_source, to_source, self._iso_of(t), recovered_at)

    # -- 主入口 ----------------------------------------------------------

    def bars(self, symbols, start, end, freq) -> FeedResult:
        now = self._now_epoch()
        avail = [s["provider"] for s in self._order if self._available(s["provider"], now)]
        reasons = []

        def _fetch(provider):
            src = self._impl[provider]
            bars = src.fetch(symbols, start, end, freq)
            self._validate(provider, bars, symbols)
            return bars

        tried = []
        first = None
        second = None
        first_provider = None
        for provider in avail:
            try:
                bars = _fetch(provider)
            except FeedError:
                tried.append(provider)
                self._mark_fail(provider, now)
                continue
            if first is None:
                first, first_provider = bars, provider
            else:
                second = (provider, bars)
                break
        if first is None:
            self._state = "DEGRADED"
            self._record_degraded("DEGRADED", "all_sources_failed", None, None)
            raise EnvError(f"feed_unavailable: feed={self.feed_name} 全部源不可用且无降级")

        # 成功路径：first 为主用值；有校验源则做冲突比对
        result_bars = first
        conflicts = set()
        if second is not None:
            sp, sbars = second
            by_key_other = {}
            for b in sbars:
                by_key_other.setdefault(_bar_key(b), []).append(b)
            for b in first:
                others = by_key_other.get(_bar_key(b))
                if not others:
                    continue
                ob = others[0]
                for f in _COMPARE_FIELDS:
                    va = getattr(b, f)
                    vb = getattr(ob, f)
                    if va is None or vb is None:
                        conflicts.add((b.market, b.code, str(b.date)))
                        self._sink.write_conflict(
                            self.feed_name, _as_of_of([b], str(self._clock())[:10]),
                            f"{b.market}.{b.code}", first_provider, 2.0 if (va or vb) else 0.0,
                            canonical_json(dict(zip(_BAR_KEYS, [b.market, b.code, b.date, b.open, b.high, b.low, b.close, b.volume, b.amount_cents]))),
                            canonical_json(dict(zip(_BAR_KEYS, [ob.market, ob.code, ob.date, ob.open, ob.high, ob.low, ob.close, ob.volume, ob.amount_cents]))),
                        )
                        break
                    d = _diff_pct_mid(float(va), float(vb))
                    if d > self._tol:
                        conflicts.add((b.market, b.code, str(b.date)))
                        self._sink.write_conflict(
                            self.feed_name, _as_of_of([b], str(self._clock())[:10]),
                            f"{b.market}.{b.code}", first_provider, d,
                            canonical_json(dict(zip(_BAR_KEYS, [b.market, b.code, b.date, b.open, b.high, b.low, b.close, b.volume, b.amount_cents]))),
                            canonical_json(dict(zip(_BAR_KEYS, [ob.market, ob.code, ob.date, ob.open, ob.high, ob.low, ob.close, ob.volume, ob.amount_cents]))),
                        )
                        break
            if conflicts:
                reasons.append("feed_conflict")

        for p in tried:
            reasons.append(f"{p}_failed")
        self._mark_success(first_provider)
        idx = next(i for i, s in enumerate(self._order) if s["provider"] == first_provider)
        state = "PRIMARY" if idx == 0 else "SECONDARY"
        if state != self._state:
            self._record_degraded(state, "route", None, first_provider)
            self._state = state

        # 快照留痕（no_redistribute：不落原始 bar）
        snap_hash = _bars_hash(result_bars)
        close_ts = max((str(b.date) for b in result_bars), default=str(end))
        lic = self._sources[first_provider].get("license", {})
        uri = None   # 本层从不存原始付费数据；uri 仅摘要/派生定位，v2.1 无派生存储 → NULL
        self._sink.write_snapshot(
            self.feed_name, freq, close_ts, None, snap_hash, uri,
            len(result_bars),
            canonical_json({"symbols": [list(s) for s in symbols], "start": start,
                            "end": end, "source": first_provider, "state": state,
                            "no_redistribute": bool(lic.get("no_redistribute", False))}),
            self._impl[first_provider].cost_hint().get("unit_price"),
            str(self._clock()),
        )
        return FeedResult(bars=result_bars, source=first_provider, state=state,
                          degraded_reasons=sorted(set(reasons)), snapshot_hash=snap_hash)

    def health(self) -> dict:
        now = self._now_epoch()
        out = {"feed": self.feed_name, "state": self._state, "sources": {}}
        for s in self._order:
            p = s["provider"]
            out["sources"][p] = {
                "cooling_until": self._cooling.get(p, (None,))[0],
                "consecutive_fails": self._fails.get(p, 0),
                "healthy": self._available(p, now) if self._cooling.get(p) else True,
            }
        return out

    # -- 校验（§6.4 失败判定：字段缺 / 行数不符 / 标的未覆盖 / 配额） ----

    def _validate(self, provider, bars, symbols):
        meta = self._sources[provider]
        src = self._impl[provider]
        caps = src.capabilities()
        syms = caps.get("symbols")
        if syms is not None:
            allowed = set(syms)
            for b in bars:
                if (b.market, b.code) not in allowed:
                    raise FeedError(f"{provider}: 标的未覆盖 {b.market}.{b.code}")
        # F8（§6.4 失败判定「标的未覆盖」，设计 §751）：返回行必须覆盖全部请求
        # symbols；缺任一 → FeedError → 该源按失败降级，禁止静默少票。
        covered = {(b.market, b.code) for b in bars}
        missing = [f"{m}.{c}" for (m, c) in symbols if (m, c) not in covered]
        if missing:
            raise FeedError(f"{provider}: 标的未覆盖 {','.join(missing)}（返回行未含请求标的）")
        required = set(meta["field_map"].keys())
        for b in bars:
            for f in required:
                v = getattr(b, {"ts": "date"}.get(f, f), None)
                if f in ("amount",) and v is None:
                    v = b.amount_cents
                if v is None:
                    raise FeedError(f"{provider}: field_map 键 {f!r} 在 bar 上缺失")
            # 非负域校验（V23 A 式前提）
            for f in ("open", "high", "low", "close", "volume", "amount_cents"):
                v = getattr(b, f)
                if v is not None and v < 0:
                    raise FeedError(f"{provider}: 字段 {f} 为负，违反 feed 非负域前提（V23）")


class SqliteFeedSink:
    """analytics.db 落表器。seq 分配与写入同一 BEGIN IMMEDIATE 事务（V16）。"""

    def __init__(self, db_path):
        import sqlite3
        self._conn = sqlite3.connect(db_path)
        self._conn.row_factory = sqlite3.Row

    def close(self):
        self._conn.close()

    def write_snapshot(self, feed, freq, bar_close_ts, version, hash_, uri, rows,
                       manifest_json, unit_price, fetched_at):
        with self._conn:
            self._conn.execute(
                "INSERT INTO feed_snapshot (feed, freq, bar_close_ts, version, hash, uri, "
                "rows, manifest_json, unit_price, fetched_at) VALUES (?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(feed, freq, bar_close_ts) DO UPDATE SET "
                "hash=excluded.hash, rows=excluded.rows, manifest_json=excluded.manifest_json, "
                "fetched_at=excluded.fetched_at",
                (feed, freq, bar_close_ts, version, hash_, uri, rows, manifest_json,
                 unit_price, fetched_at),
            )

    def write_degraded(self, feed, as_of, level, reason, from_source, to_source,
                       occurred_at, recovered_at=None):
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            seq = (self._conn.execute(
                "SELECT MAX(seq) FROM feed_degraded WHERE feed=? AND as_of=?",
                (feed, as_of)).fetchone()[0] or 0) + 1
            self._conn.execute(
                "INSERT INTO feed_degraded (feed, as_of, seq, level, reason, from_source, "
                "to_source, occurred_at, recovered_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (feed, as_of, seq, level, reason, from_source, to_source,
                 occurred_at, recovered_at),
            )

    def write_conflict(self, feed, as_of, symbol, kept_source, diff_pct, hash_a, hash_b):
        with self._conn:
            self._conn.execute(
                "INSERT INTO feed_conflict (feed, as_of, symbol, kept_source, diff_pct, "
                "hash_a, hash_b) VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(feed, as_of, symbol) DO UPDATE SET "
                "diff_pct=excluded.diff_pct, hash_a=excluded.hash_a, hash_b=excluded.hash_b",
                (feed, as_of, symbol, kept_source, diff_pct, hash_a, hash_b),
            )


class FeedMarketReader:
    """§6.3 桥接：freq=1d 走原 sqlite reader，freq<1d 走 FeedRouter；模块零改动。"""

    def __init__(self, base_reader, router: FeedRouter):
        self._base = base_reader
        self._router = router

    def bars(self, market, code, start, end, freq="1d", as_of=None):
        if freq == "1d":
            return self._base.bars(market, code, start, end, freq=freq, as_of=as_of)
        return self._router.bars([(market, code)], start, end, freq).bars

    def cross_section(self, date, fields, freq="1d", as_of=None):
        if freq == "1d":
            return self._base.cross_section(date, fields, freq=freq, as_of=as_of)
        raise EnvError(f"feed_cross_section_unsupported: 分钟级截面请经 FeedRouter.bars 获取")

    def trading_days(self, start, end, as_of=None):
        return self._base.trading_days(start, end, as_of=as_of)

    def daily_dates(self, start, end, as_of=None):
        return self._base.daily_dates(start, end, as_of=as_of)

    def meta(self, market, code):
        return self._base.meta(market, code)

    def universe_attributes(self, as_of=None):
        return self._base.universe_attributes(as_of=as_of)

    @property
    def data_as_of(self):
        return self._base.data_as_of
