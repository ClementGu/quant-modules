"""feed 层验收测试（第4单 v2.1 §10.5：A-24~A-27 + §6.2 配置负例）。

全部用假源 + 内存/临时 sqlite，不依赖外网与真实 market.db。
"""

import os
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.errors import EnvError  # noqa: E402
from feed.config import load_config  # noqa: E402
from feed.router import FeedRouter, SqliteFeedSink, _diff_pct_mid  # noqa: E402
from feed.source import FakeSource  # noqa: E402

BASE_CFG = {
    "feeds": [{
        "feed": "bar_1m",
        "sources": [
            {"provider": "A", "priority": 1, "freq_support": ["1min"],
             "rate_limit": {"per_minute": 200, "burst": 20}, "timeout_ms": 3000,
             "retry": {"max": 2, "backoff_ms": 500},
             "field_map": {"ts": "ts", "open": "open", "high": "high", "low": "low",
                           "close": "close", "volume": "volume", "amount": "amount"},
             "license": {"no_redistribute": True, "no_raw_display": True},
             "clock_source": "exchange", "bar_close_policy": "on_bar_close",
             "stitch_policy": "no_stitch"},
            {"provider": "B", "priority": 2, "freq_support": ["1min"],
             "rate_limit": {"per_minute": 100, "burst": 10}, "timeout_ms": 3000,
             "retry": {"max": 2, "backoff_ms": 500},
             "field_map": {"ts": "ts", "open": "open", "high": "high", "low": "low",
                           "close": "close", "volume": "volume", "amount": "amount"},
             "license": {"no_redistribute": False, "no_raw_display": False},
             "clock_source": "exchange", "bar_close_policy": "on_bar_close",
             "stitch_policy": "no_stitch"},
        ],
    }],
    "degrade": {"fail_threshold": 3, "cooling_base_min": 5, "cooling_max_min": 60,
                "conflict_tolerance_pct": 0.001},
}

TS1 = ("2026-12-17T09:31:00", "2026-12-17T09:32:00")
TS2 = ("2026-12-17T10:00:00",)


def _mk_db():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    con = sqlite3.connect(path)
    mig = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "migrations", "0008_feed.sql")
    con.executescript(open(mig, encoding="utf-8").read())
    con.close()
    return path


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def _router(sources, cfg=None, clock=None, db=None):
    cfg = cfg or BASE_CFG
    sink = SqliteFeedSink(db)
    return FeedRouter(cfg, sources, clock or Clock(), sink, feed_name="bar_1m"), sink


def _ok_sources(price_a=10.0, price_b=10.0, ts=TS1):
    a = FakeSource(provider="A", bar_ts_list=ts, price=price_a)
    b = FakeSource(provider="B", bar_ts_list=ts, price=price_b)
    return {"A": a, "B": b}


def test_A24_snapshot_multi_bar_close_ts_and_degraded_seq():
    """A-24：同 feed 同日两个 bar_close_ts 两行共存；feed_degraded 多次迁移 seq 递增不撞键。"""
    db = _mk_db()
    try:
        r, sink = _router(_ok_sources(ts=TS1), db=db)
        r.bars([("sz", "000001")], "2026-12-17T09:30", "2026-12-17T09:33", "1min")
        r2 = FeedRouter(BASE_CFG, {"A": FakeSource(provider="A", bar_ts_list=TS2),
                                   "B": FakeSource(provider="B", bar_ts_list=TS2)},
                        Clock(), sink, feed_name="bar_1m")
        r2.bars([("sz", "000001")], "2026-12-17T09:59", "2026-12-17T10:01", "1min")
        con = sqlite3.connect(db)
        rows = con.execute("SELECT bar_close_ts FROM feed_snapshot WHERE feed='bar_1m'").fetchall()
        assert len(rows) == 2, rows          # 两个 close_ts 共存（PK 含 bar_close_ts）
        # degraded 事件行（两次 PRIMARY 记录）seq 递增
        deg = con.execute("SELECT seq, level FROM feed_degraded WHERE feed='bar_1m' ORDER BY seq").fetchall()
        assert [d[0] for d in deg] == list(range(1, len(deg) + 1)), deg
        con.close()
    finally:
        os.remove(db)


def test_A25_cooling_recovery():
    """A-25：A 连续 3 次失败 → COOLING 跳过；B 顶上（SECONDARY）；冷却期满 health() 成功 → RECOVERED 回切。"""
    db = _mk_db()
    try:
        a = FakeSource(provider="A", bar_ts_list=TS1, fail_seq=["429", "timeout", "429", None, None])
        b = FakeSource(provider="B", bar_ts_list=TS1)
        clock = Clock(1000.0)
        r, sink = _router({"A": a, "B": b}, clock=clock, db=db)
        res = r.bars([("sz", "000001")], "s", "e", "1min")       # A 失败1 → B
        assert res.source == "B" and res.state == "SECONDARY", res
        r.bars([("sz", "000001")], "s", "e", "1min")             # A 失败2
        r.bars([("sz", "000001")], "s", "e", "1min")             # A 失败3 → COOLING
        con = sqlite3.connect(db)
        cool = con.execute("SELECT level, from_source FROM feed_degraded WHERE level='COOLING'").fetchall()
        assert cool == [("COOLING", "A")], cool
        con.close()
        assert "A" in r._cooling
        # 冷却期内：A 被跳过（不再消耗 fetch 配额）
        calls_before = a.fetch_calls
        r.bars([("sz", "000001")], "s", "e", "1min")
        assert a.fetch_calls == calls_before, "COOLING 期内不应调用 A"
        # 时间推进过冷却 + health ok → 探活成功回切 A（priority 1）
        clock.t += 5 * 60 + 1
        res2 = r.bars([("sz", "000001")], "s", "e", "1min")
        assert res2.source == "A" and res2.state == "PRIMARY", res2
        con = sqlite3.connect(db)
        rec = con.execute("SELECT level, reason FROM feed_degraded WHERE level='RECOVERED'").fetchall()
        assert rec == [("RECOVERED", "health_probe_ok")], rec
        con.close()
    finally:
        os.remove(db)


def test_A25b_all_sources_fail_env_error():
    db = _mk_db()
    try:
        a = FakeSource(provider="A", bar_ts_list=TS1, fail_seq=["429"] * 5)
        b = FakeSource(provider="B", bar_ts_list=TS1, fail_seq=["timeout"] * 5)
        r, _ = _router({"A": a, "B": b}, db=db)
        try:
            r.bars([("sz", "000001")], "s", "e", "1min")
            assert False, "全源失败应 EnvError(2) feed_unavailable"
        except EnvError as e:
            assert "feed_unavailable" in str(e) and e.code == 2
    finally:
        os.remove(db)


def test_A26_conflict_keeps_priority_min_not_average():
    """A-26：两源同 bar 差异超容差 → feed_conflict 一行、取 priority 最小源值、结果不等于两源平均。"""
    db = _mk_db()
    try:
        a = FakeSource(provider="A", bar_ts_list=TS1, price=10.0)
        b = FakeSource(provider="B", bar_ts_list=TS1, price=10.02)   # 中点差 ≈0.002 > 0.001
        r, _ = _router({"A": a, "B": b}, db=db)
        res = r.bars([("sz", "000001")], "s", "e", "1min")
        closes = [bar.close for bar in res.bars]
        assert all(c == 10.0 for c in closes), f"必须取主源值，got {closes}"
        assert 10.01 not in closes, "禁止取平均"
        assert "feed_conflict" in res.degraded_reasons, res.degraded_reasons
        con = sqlite3.connect(db)
        rows = con.execute("SELECT kept_source, diff_pct, hash_a, hash_b FROM feed_conflict").fetchall()
        assert len(rows) == 1 and rows[0][0] == "A", rows
        assert abs(rows[0][1] - _diff_pct_mid(10.0, 10.02)) < 1e-12
        # H1（门禁 high/security）：A 为 no_redistribute 源（BASE_CFG），hash_a/hash_b
        # 必须是 sha256 摘要而非 OHLCV 明文（§6.5 只存 hash/rows/manifest）。
        for h in (rows[0][2], rows[0][3]):
            assert h and len(h) == 64 and all(c in "0123456789abcdef" for c in h), \
                f"hash 列必须是 sha256 hex，got {h!r}"
            assert not h.lstrip().startswith("{"), "hash 列不得存明文 JSON bar"
        from feed.router import _bars_hash
        # PK(feed,as_of,symbol) 同票双 bar → upsert 留最后一次写入（末根时间戳）
        bbars = b.fetch([("sz", "000001")], "s", "e", "1min")
        assert rows[0][2] == _bars_hash([res.bars[-1]]), \
            "hash_a 口径须与 feed_snapshot.hash 同函数（末根 bar 摘要）"
        assert rows[0][3] == _bars_hash([bbars[-1]]), "hash_b 同为摘要口径，非明文"
        con.close()
    finally:
        os.remove(db)


def test_A26b_diff_pct_edge_cases():
    """非负域边界：双零不算冲突；单边零有定义（=2.0）；相等=0。"""
    assert _diff_pct_mid(0.0, 0.0) == 0.0
    assert _diff_pct_mid(10.0, 10.0) == 0.0
    assert _diff_pct_mid(0.0, 5.0) == 2.0      # 单边零仍有定义，照常判冲突
    db = _mk_db()
    try:
        # 两源全零价 bar：相等 → 无冲突行
        z1 = FakeSource(provider="A", bar_ts_list=TS1, price=0.0)
        z2 = FakeSource(provider="B", bar_ts_list=TS1, price=0.0)
        r, _ = _router({"A": z1, "B": z2}, db=db)
        res = r.bars([("sz", "000001")], "s", "e", "1min")
        assert "feed_conflict" not in res.degraded_reasons
        con = sqlite3.connect(db)
        assert con.execute("SELECT COUNT(*) FROM feed_conflict").fetchone()[0] == 0
        con.close()
    finally:
        os.remove(db)


def test_H2_verifier_success_resets_fail_streak():
    """H2（门禁 high/bug）：验证源（第二源）成功必须同样重置连败计数。

    旧行为只 _mark_success(first_provider)：B 先败 2 次、之后多次作为验证源
    成功仍不清零，再败 1 次即攒到阈值误入 COOLING。
    """
    db = _mk_db()
    try:
        a = FakeSource(provider="A", bar_ts_list=TS1)
        b = FakeSource(provider="B", bar_ts_list=TS1,
                       fail_seq=["429", "429", None, None, "429"])
        r, _ = _router({"A": a, "B": b}, db=db)
        syms = [("sz", "000001")]
        r.bars(syms, "s", "e", "1min")
        assert r._fails["B"] == 1, r._fails
        r.bars(syms, "s", "e", "1min")
        assert r._fails["B"] == 2, r._fails          # 阈值 3，未冷却
        r.bars(syms, "s", "e", "1min")               # B 验证成功 #1
        assert r._fails["B"] == 0, ("验证源成功应清连败（旧行为=2）", r._fails)
        r.bars(syms, "s", "e", "1min")               # B 验证成功 #2
        assert r._fails["B"] == 0, r._fails
        r.bars(syms, "s", "e", "1min")               # B 再败 1 次
        assert r._fails["B"] == 1 and "B" not in r._cooling, \
            ("旧行为此处 2+1=3 已误入 COOLING", r._fails, list(r._cooling))
        assert r._state == "PRIMARY"                  # 主用恒 A，路由不受扰动
    finally:
        os.remove(db)


def test_A27_no_redistribute_uri_null_and_no_raw_rows():
    db = _mk_db()
    try:
        r, _ = _router(_ok_sources(), db=db)      # A: no_redistribute=True（BASE_CFG）
        res = r.bars([("sz", "000001")], "s", "e", "1min")
        assert res.source == "A"
        con = sqlite3.connect(db)
        row = con.execute("SELECT uri, hash, rows FROM feed_snapshot").fetchone()
        assert row[0] is None, "no_redistribute 源 uri 必须 NULL"
        assert row[1] and row[2] == 2, row                # hash 非空 + 行数=2 ts × 1 symbol
        # 库内不存在任何原始 bar 表/行
        tables = [t[0] for t in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        assert not any("bar" in t or "raw" in t for t in tables), tables
        mani = con.execute("SELECT manifest_json FROM feed_snapshot").fetchone()[0]
        assert '"no_redistribute":true' in mani   # canonical_json 紧凑分隔（无空格）
        con.close()
    finally:
        os.remove(db)


def test_config_credential_inline_rejected():
    """V18：配置里出现凭据值 → EnvError(2) feed_credential_inline（不落盘原则的机械拦截）。"""
    import copy
    bad = copy.deepcopy(BASE_CFG)
    bad["feeds"][0]["sources"][0]["api_token"] = "abc123"
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "feed.yaml")
        import yaml
        with open(p, "w", encoding="utf-8") as f:
            yaml.dump(bad, f, allow_unicode=True)
        try:
            load_config(p)
            assert False, "应 EnvError feed_credential_inline"
        except EnvError as e:
            assert "feed_credential_inline" in str(e) and e.code == 2


def test_config_stitch_policy_and_missing_field_rejected():
    import copy
    import yaml
    with tempfile.TemporaryDirectory() as td:
        bad = copy.deepcopy(BASE_CFG)
        bad["feeds"][0]["sources"][0]["stitch_policy"] = "cross_stitch"
        p = os.path.join(td, "a.yaml")
        with open(p, "w", encoding="utf-8") as f:
            yaml.dump(bad, f, allow_unicode=True)
        try:
            load_config(p)
            assert False
        except EnvError as e:
            assert "stitch_policy" in str(e) and e.code == 2

        bad2 = copy.deepcopy(BASE_CFG)
        del bad2["feeds"][0]["sources"][0]["timeout_ms"]
        p2 = os.path.join(td, "b.yaml")
        with open(p2, "w", encoding="utf-8") as f:
            yaml.dump(bad2, f, allow_unicode=True)
        try:
            load_config(p2)
            assert False
        except EnvError as e:
            assert "timeout_ms" in str(e)

        try:
            load_config(os.path.join(td, "nonexist.yaml"))
            assert False
        except EnvError as e:
            assert "文件缺失" in str(e)


def test_F8_rowcount_short_response_degrades():
    """F8：源返回行未覆盖请求 symbols → 失败判定走降级，禁止静默少票。

    设计 §6.4/§751：「行数与请求区间不符 / 标的未覆盖」属失败判定。
    实测锚（workbuddy）：请求 2 ts 只回 1 行曾被静默接受。
    """
    db = _mk_db()
    a = FakeSource(provider="A", bar_ts_list=TS1, fail_seq=["rowcount"])
    b = FakeSource(provider="B", bar_ts_list=TS1)
    r, _ = _router({"A": a, "B": b}, db=db)
    res = r.bars([("sz", "000001"), ("sz", "000002")], "2026-12-17", "2026-12-17", "1min")
    assert res.source == "B" and res.state == "SECONDARY", res
    assert "A_failed" in res.degraded_reasons, res.degraded_reasons
    covered = {(x.market, x.code) for x in res.bars}
    assert covered == {("sz", "000001"), ("sz", "000002")}, covered  # 次源补全，不得缺票
    # 反例：全源都缺票 → EnvError(2) feed_unavailable，不得带缺票成功返回
    a2 = FakeSource(provider="A", bar_ts_list=TS1, fail_seq=["rowcount"] * 8)
    b2 = FakeSource(provider="B", bar_ts_list=TS1, fail_seq=["rowcount"] * 8)
    r2, _ = _router({"A": a2, "B": b2}, db=_mk_db())
    try:
        r2.bars([("sz", "000001"), ("sz", "000002")], "2026-12-17", "2026-12-17", "1min")
        assert False, "全源缺票应 EnvError(2)"
    except EnvError as e:
        assert "feed_unavailable" in str(e) and e.code == 2


def test_F6_degraded_record_single_clock_sample():
    """F6：feed_degraded 的 as_of 与 occurred_at 必须同一次 clock() 采样派生。

    注入逐次 +1 天的时钟：修复前 _record_degraded 调 clock() 两次，
    跨日时 as_of=12-17 而 occurred_at=12-18；修复后两值恒同日。
    """
    from datetime import datetime, timedelta

    class DaySteppingClock:
        def __init__(self, start="2026-12-17T10:00:00"):
            self._t = datetime.fromisoformat(start)

        def __call__(self):
            v = self._t.isoformat()
            self._t += timedelta(days=1)
            return v

    db = _mk_db()
    a = FakeSource(provider="A", bar_ts_list=TS1, fail_seq=["429"])
    b = FakeSource(provider="B", bar_ts_list=TS1)
    r, _ = _router({"A": a, "B": b}, clock=DaySteppingClock(), db=db)
    r.bars([("sz", "000001")], "2026-12-17", "2026-12-17", "1min")
    con = sqlite3.connect(db)
    rows = con.execute("SELECT as_of, occurred_at, level, reason FROM feed_degraded").fetchall()
    con.close()
    assert rows, "A 失败路由到 B 应留 route 降级痕"
    for as_of, occurred, level, reason in rows:
        assert occurred[:10] == as_of, (level, reason, as_of, occurred)


def test_repo_feed_yaml_loads_and_migrations_idempotent():
    """仓库自带 feed.yaml 必须能通过自身 schema 校验；0008 双跑幂等。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cfg = load_config(os.path.join(root, "feed", "feed.yaml"))
    assert cfg["feeds"][0]["feed"] == "bar_1m"
    mig = os.path.join(root, "migrations", "0008_feed.sql")
    con = sqlite3.connect(":memory:")
    sql = open(mig, encoding="utf-8").read()
    con.executescript(sql)
    con.executescript(sql)
    names = {t[0] for t in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"feed_snapshot", "feed_degraded", "feed_conflict"} <= names


def main():
    import traceback
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except Exception:
            failed += 1
            print(f"FAIL {fn.__name__}")
            traceback.print_exc()
    total = len(tests)
    print(f"{total - failed}/{total} PASS")
    if failed:
        sys.exit(1)
    print("ALL PASS")


if __name__ == "__main__":
    main()
