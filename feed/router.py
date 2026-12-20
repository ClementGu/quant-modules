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

from core.errors import DataError, EnvError
from core.signal import canonical_json
from feed.source import FeedError

import hashlib
import re

# 门禁 #4：删除未引用的 _LEVELS / _HASH_STRIP（后者对 _BAR_KEYS 恒真）、
# 未用的 Bar 导入与 _now_iso()；field 保留——FeedResult.license（门禁 #20）在用。
_COMPARE_FIELDS = ("open", "high", "low", "close", "volume", "amount_cents")
_BAR_KEYS = ("market", "code", "date", "open", "high", "low", "close", "volume", "amount_cents")
_DATE_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}")


@dataclass(frozen=True)
class FeedResult:
    bars: list
    source: str
    state: str           # PRIMARY | SECONDARY | DEGRADED | COOLING
    degraded_reasons: list
    snapshot_hash: str
    # 门禁 #20：license 随结果透传（no_raw_display 此前只在校验层出现、
    # 从未到达下游展示/导出侧）。缺省空 dict = 不施加额外展示限制。
    license: dict = field(default_factory=dict)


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
        {k: getattr(b, k) for k in _BAR_KEYS if getattr(b, k, None) is not None}
        for b in bars
    ]
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _scope_hash(symbols):
    """V28：请求标的集合的规范化哈希——去重 + 字典序排序后
    sha256(canonical_json(...))；不同调用顺序必须同哈希（幂等 upsert 前提）。"""
    uniq = sorted({(str(m), str(c)) for (m, c) in symbols})
    return hashlib.sha256(canonical_json([list(x) for x in uniq]).encode("utf-8")).hexdigest()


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
        self._backoff = {}            # provider -> 上次退避秒数（跨恢复周期记忆，P38）
        self._state = "PRIMARY"

    # -- 时钟辅助：clock() 可为 ISO 串或 epoch 数（测试可注入） ----------

    def _now_epoch(self):
        v = self._clock()
        if isinstance(v, (int, float)):
            return float(v)
        from datetime import datetime
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()

    def _iso_of(self, v):
        if isinstance(v, (int, float)):
            from datetime import datetime, timezone
            return datetime.fromtimestamp(float(v), timezone.utc).strftime("%Y-%m-%d")
        return str(v)

    def _stamp_of(self, v):
        """事件时间戳（门禁 #3）：数字时钟也保留时分秒；ISO 路径原样。
        as_of 派生一律再 [:10] 截日期。"""
        if isinstance(v, (int, float)):
            from datetime import datetime, timezone
            return datetime.fromtimestamp(float(v), timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        return str(v)

    def _today(self):
        return self._iso_of(self._clock())[:10]

    def _health_ok(self, provider):
        try:
            h = self._impl[provider].health()
        except Exception:
            return False
        return bool(h.get("ok")) and (h.get("quota_left") is None or h.get("quota_left", 0) > 0)

    def _mark_fail(self, provider, now):
        self._fails[provider] = self._fails.get(provider, 0) + 1
        if self._fails[provider] >= self._fail_threshold:
            # 门禁 P38：退避序列存独立状态——_cooling 恢复时被删，此前指数退避恒从
            # cooling_base_min 重来，docstring「起指数退避、上限 max」不成立。
            prev = self._backoff.get(provider)
            backoff = self._cool_base_s if prev is None else min(prev * 2, self._cool_max_s)
            self._backoff[provider] = backoff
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
            self._backoff[provider] = backoff   # 门禁 N23：探活失败的延长退避同入册
        return False

    def _record_degraded(self, level, reason, from_source, to_source, recovered_at=None):
        # F6：一次采样 clock() 同时派生 as_of 与 occurred_at。注入跨日时钟时，
        # 修复前两次 clock() 会把事件两半钉到不同 as_of 日（实测 12-17/12-18）。
        t = self._clock()
        self._sink.write_degraded(self.feed_name, self._iso_of(t)[:10], level, reason,
                                  from_source, to_source, self._stamp_of(t), recovered_at)

    # -- 主入口 ----------------------------------------------------------

    def bars(self, symbols, start, end, freq) -> FeedResult:
        # 门禁 #17：freq_support 是声明并被 capabilities 暴露的硬约束——
        # 路由前先按 freq 过滤源；无任何源声明支持 → DataError(1)（请求问题，
        # 与 SqliteMarketReader._check_freq 同口径，门禁 #10）；有支持但全在
        # 冷却 → 走原 feed_unavailable(EnvError 2) 环境路径。
        supported = [s for s in self._order if freq in (s.get("freq_support") or [])]
        if not supported:
            raise DataError(f"feed_freq_unsupported: feed={self.feed_name} 无源声明支持 freq={freq!r}")
        now = self._now_epoch()
        avail = [s["provider"] for s in supported if self._available(s["provider"], now)]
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
        empty_provider = None
        for provider in avail:
            try:
                bars = _fetch(provider)
            except FeedError:
                tried.append(provider)
                self._mark_fail(provider, now)
                continue
            # 门禁 H1：空结果不占主用位——继续向后要数，健康次源不得被空主源静默吞掉；
            # 全部可用源皆空才按合法空窗口收口（保留 #4 语义）。
            if not bars:
                if empty_provider is None:
                    empty_provider = provider
                continue
            if first is None:
                first, first_provider = bars, provider
            else:
                second = (provider, bars)
                break
        if first is None:
            if empty_provider is not None:
                first, first_provider = [], empty_provider
            else:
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
                    # 门禁 #21：双 None = 无信息，不算冲突（此前被记 0.0 差异的
                    # 假冲突行）；单边 None = 不可比，按最大偏差 2.0 恒留痕
                    # （覆盖旧式 `2.0 if (va or vb) else 0.0` 在 0/None 组合下算 0 的错）。
                    if va is None and vb is None:
                        continue
                    if va is None or vb is None:
                        d = 2.0
                    else:
                        d = _diff_pct_mid(float(va), float(vb))
                        if d <= self._tol:
                            continue
                    conflicts.add((b.market, b.code, str(b.date)))
                    self._sink.write_conflict(
                        self.feed_name, _as_of_of([b], self._today()),
                        f"{b.market}.{b.code}", first_provider, d,
                        _bars_hash([b]), _bars_hash([ob]), str(b.date),
                    )
                    break
            if conflicts:
                reasons.append("feed_conflict")

        for p in tried:
            reasons.append(f"{p}_failed")
        # H2：本次实际返回数据的源（主用 + 验证源）都要重置连败计数，
        # 否则验证源历史失败会跨成功累积，攒够阈值误入 COOLING。
        self._mark_success(first_provider)
        if second is not None:
            self._mark_success(second[0])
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
                            "no_redistribute": bool(lic.get("no_redistribute", False)),
                            "no_raw_display": bool(lic.get("no_raw_display", False))}),
            self._impl[first_provider].cost_hint().get("unit_price"),
            self._stamp_of(self._clock()),
            _scope_hash(symbols),
        )
        return FeedResult(bars=result_bars, source=first_provider, state=state,
                          degraded_reasons=sorted(set(reasons)), snapshot_hash=snap_hash,
                          license={"no_redistribute": bool(lic.get("no_redistribute", False)),
                                   "no_raw_display": bool(lic.get("no_raw_display", False))})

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
        # F8（§6.4 失败判定「标的未覆盖」，设计 §751）+ 门禁#4（high）语义分层：
        # - 全空结果 = 合法空窗口（停牌/非交易日/上市前），与日线 reader 对停牌票
        #   返回 [] 一致：接受空、不记源失败、不推 COOLING。
        # - 非空但缺票 = 源漏票 → FeedError → 该源按失败降级，禁止静默少票。
        if bars:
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


def _sink_wrap(fn):
    """门禁 P44：sink 写方法统一 sqlite→EnvError(2) 映射（core/errors §3.6 禁裸抛 sqlite）。"""
    import sqlite3 as _sq
    from core.errors import QuantError

    def inner(*a, **kw):
        try:
            return fn(*a, **kw)
        except QuantError:
            raise
        except _sq.IntegrityError as e:
            # 门禁 N27：数据违反约束 = DataError(1)（core/errors §3.6 分型）
            raise DataError(f"feed_sink_constraint: {e}") from e
        except _sq.Error as e:
            msg = str(e).lower()
            # 门禁21#4(L4)：旧表缺列写入选 no such column，同样归 schema 诊断；
            # 未知 sqlite 错误按 §3.6「拿不准落 1」对齐 _wrap_sqlite 分型。
            if ("no such table" in msg or "no such column" in msg
                    or "has no column" in msg
                    or "on conflict clause does not match" in msg):
                # 门禁23#13（medium，M13）：旧表缺列的 INSERT 实际报 "has no column named"、
                # 旧 PK 报 "ON CONFLICT ... does not match"——两种都是 schema 漂移诊断。
                raise EnvError(f"feed_schema_missing: 0008 未应用或旧结构: {e}") from e
            if "locked" in msg or "busy" in msg:
                raise EnvError(f"feed_db_busy: {e}") from e
            raise DataError(f"feed_sink_error: {e}") from e
    inner.__name__ = fn.__name__
    return inner


class SqliteFeedSink:
    """analytics.db 落表器。seq 分配与写入同一 BEGIN IMMEDIATE 事务（V16）。"""

    def __init__(self, db_path):
        import sqlite3
        self._conn = sqlite3.connect(db_path)
        self._conn.row_factory = sqlite3.Row

    def close(self):
        self._conn.close()

    @_sink_wrap
    def write_snapshot(self, feed, freq, bar_close_ts, version, hash_, uri, rows,
                       manifest_json, unit_price, fetched_at, scope_hash):
        with self._conn:
            self._conn.execute(
                "INSERT INTO feed_snapshot (feed, freq, bar_close_ts, version, hash, uri, "
                "rows, manifest_json, unit_price, fetched_at, scope_hash) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?) "
                # 门禁 #16：重跑命中同键时 version/uri/unit_price 也要刷新，
                # 否则 failover 换源后行内单价/版本停留首写值（价不随源走）。
                "ON CONFLICT(feed, freq, bar_close_ts, scope_hash) DO UPDATE SET "
                "hash=excluded.hash, rows=excluded.rows, manifest_json=excluded.manifest_json, "
                "fetched_at=excluded.fetched_at, version=excluded.version, "
                "uri=excluded.uri, unit_price=excluded.unit_price",
                (feed, freq, bar_close_ts, version, hash_, uri, rows, manifest_json,
                 unit_price, fetched_at, scope_hash),
            )

    @_sink_wrap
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

    @_sink_wrap
    def write_conflict(self, feed, as_of, symbol, kept_source, diff_pct, hash_a, hash_b,
                       bar_ts):
        with self._conn:
            self._conn.execute(
                "INSERT INTO feed_conflict (feed, as_of, symbol, kept_source, diff_pct, "
                "hash_a, hash_b, bar_ts) VALUES (?,?,?,?,?,?,?,?) "
                # 门禁 #5：换主源后的再冲突必须同步 kept_source，否则行内
                # kept_source 与实际保留言不一致（同键覆盖语义下必须全列自洽）。
                # 注：同日同票多条 bar 冲突互相覆盖的根因是 PK 粒度（门禁 #12），
                # 属设计层，已单列提请裁定。
                "ON CONFLICT(feed, as_of, symbol, bar_ts) DO UPDATE SET "
                "kept_source=excluded.kept_source, diff_pct=excluded.diff_pct, "
                "hash_a=excluded.hash_a, hash_b=excluded.hash_b",
                (feed, as_of, symbol, kept_source, diff_pct, hash_a, hash_b, bar_ts),
            )


class FeedMarketReader:
    """§6.3 桥接：freq=1d 走原 sqlite reader，freq<1d 走 FeedRouter；模块零改动。"""

    def __init__(self, base_reader, router: FeedRouter):
        self._base = base_reader
        self._router = router

    def bars(self, market, code, start, end, freq="1d", as_of=None):
        if freq == "1d":
            return self._base.bars(market, code, start, end, freq=freq, as_of=as_of)
        rows = self._router.bars([(market, code)], start, end, freq).bars
        # 门禁 #19：与日线路径同规「无截断不存在」——as_of 给定时分钟 bar 必须
        # 按日期前缀截断，杜绝 PIT 泄漏未来分钟行；as_of=None（实时）不截。
        if as_of is not None:
            rows = [b for b in rows if str(b.date)[:10] <= as_of]
        return rows

    def cross_section(self, date, fields, freq="1d", as_of=None):
        if freq == "1d":
            return self._base.cross_section(date, fields, freq=freq, as_of=as_of)
        # 门禁 #10：不支持的请求频率/形态与 SqliteMarketReader._check_freq 同口径
        # 走 DataError(1)（DATA=请求/校验问题；ENV=环境不足）。
        raise DataError("feed_cross_section_unsupported: 分钟级截面请经 FeedRouter.bars 获取")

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
