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
        # V28 双向断言：同 scope 重跑幂等 1 行；同窗异 scope（逐票）分行
        r.bars([("sz", "000001")], "2026-12-17T09:30", "2026-12-17T09:33", "1min")
        r3 = FeedRouter(BASE_CFG, {"A": FakeSource(provider="A", bar_ts_list=TS1),
                                   "B": FakeSource(provider="B", bar_ts_list=TS1)},
                        Clock(), sink, feed_name="bar_1m")
        r3.bars([("sz", "000002")], "2026-12-17T09:30", "2026-12-17T09:33", "1min")
        con = sqlite3.connect(db)
        rows = con.execute("SELECT bar_close_ts, scope_hash FROM feed_snapshot WHERE feed='bar_1m'").fetchall()
        assert len(rows) == 3, rows          # TS1票1 / TS1票2（异 scope 分行）/ TS2；重跑未增行（幂等）
        assert len({(x[0], x[1]) for x in rows}) == 3, rows
        assert rows and all(x[1] and len(x[1]) == 64 for x in rows), rows  # scope_hash 全为摘要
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
        rows = con.execute("SELECT kept_source, diff_pct, hash_a, hash_b, bar_ts FROM feed_conflict ORDER BY bar_ts").fetchall()
        # V27：两 ts 双冲突 → 2 行（旧期望 1 行作废；同日不再互相覆盖）
        assert len(rows) == 2 and all(x[0] == "A" for x in rows), rows
        assert [x[4] for x in rows] == [str(x.date) for x in res.bars[:2]] or \
            sorted(x[4] for x in rows) == sorted(str(x.date) for x in res.bars), rows
        for x in rows:
            assert abs(x[1] - _diff_pct_mid(10.0, 10.02)) < 1e-12
        # H1（门禁 high/security）：A 为 no_redistribute 源（BASE_CFG），hash_a/hash_b
        # 必须是 sha256 摘要而非 OHLCV 明文（§6.5 只存 hash/rows/manifest）。
        for h in (rows[0][2], rows[0][3]):
            assert h and len(h) == 64 and all(c in "0123456789abcdef" for c in h), \
                f"hash 列必须是 sha256 hex，got {h!r}"
            assert not h.lstrip().startswith("{"), "hash 列不得存明文 JSON bar"
        from feed.router import _bars_hash
        # V27 后每根 bar 独立行：hash 口径仍须与 feed_snapshot.hash 同函数
        bbars = b.fetch([("sz", "000001")], "s", "e", "1min")
        assert {x[2] for x in rows} == {_bars_hash([x]) for x in res.bars}, "hash_a 摘要口径"
        assert {x[3] for x in rows} == {_bars_hash([x]) for x in bbars}, "hash_b 摘要口径，非明文"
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


# ================= 门禁 21 条 · 实现层修复回归（G 系列） =================

import copy
import yaml as _yaml  # noqa: E402


def _write_cfg(mut):
    fd, path = tempfile.mkstemp(suffix=".yaml")
    os.close(fd)
    cfg = copy.deepcopy(BASE_CFG)
    mut(cfg)
    with open(path, "w", encoding="utf-8") as f:
        _yaml.safe_dump(cfg, f)
    return path


def test_G3_numeric_clock_full_stamp():
    """门禁 #3：数字时钟下 occurred_at 必须保留时分（旧仅日期，跨事件不可排序）。"""
    db = _mk_db()
    try:
        a = FakeSource(provider="A", bar_ts_list=TS1, fail_seq=["429"])
        b = FakeSource(provider="B", bar_ts_list=TS1)
        r, _ = _router({"A": a, "B": b}, clock=Clock(t=1797000000.0), db=db)
        r.bars([("sz", "000001")], "s", "e", "1min")
        row = sqlite3.connect(db).execute(
            "SELECT as_of, occurred_at FROM feed_degraded").fetchone()
        assert row and "T" in row[1] and len(row[1]) > 10, row
        assert row[1][:10] == row[0], row
    finally:
        os.remove(db)


def test_G5_conflict_upsert_refreshes_kept_source():
    """门禁 #5 + V27：同 bar_ts 再冲突必须全列刷新 kept_source；异 bar_ts 必须分行互不覆写。"""
    db = _mk_db()
    sink = SqliteFeedSink(db)
    sink.write_conflict("bar_1m", "2026-12-17", "sz.000001", "A", 0.002, "h1", "h2", "2026-12-17T09:31:00")
    sink.write_conflict("bar_1m", "2026-12-17", "sz.000001", "B", 0.004, "h3", "h4", "2026-12-17T09:31:00")
    sink.write_conflict("bar_1m", "2026-12-17", "sz.000001", "A", 0.003, "h5", "h6", "2026-12-17T09:32:00")
    rows = sqlite3.connect(db).execute(
        "SELECT bar_ts, kept_source, diff_pct, hash_a FROM feed_conflict ORDER BY bar_ts").fetchall()
    sink.close()
    os.remove(db)
    assert len(rows) == 2, rows                      # V27：两 bar 两行（旧 PK 会合成 1 行）
    assert rows[0] == ("2026-12-17T09:31:00", "B", 0.004, "h3"), rows[0]   # 同键全列刷新
    assert rows[1] == ("2026-12-17T09:32:00", "A", 0.003, "h5"), rows[1]


def test_G6_required_keys_wired_and_G7_empty_freq_rejected():
    """门禁 #6/#7：_SOURCE_REQUIRED 接线生效；freq_support: [] 必须拒绝。"""
    def drop_priority(cfg):
        del cfg["feeds"][0]["sources"][0]["priority"]

    p = _write_cfg(drop_priority)
    try:
        load_config(p)
        assert False, "缺 priority 应 EnvError"
    except EnvError as e:
        assert "priority" in str(e)
    finally:
        os.remove(p)

    def empty_freq(cfg):
        cfg["feeds"][0]["sources"][0]["freq_support"] = []

    p = _write_cfg(empty_freq)
    try:
        load_config(p)
        assert False, "freq_support=[] 应 EnvError（all([]) 恒真旧洞）"
    except EnvError as e:
        assert "freq_support" in str(e)
    finally:
        os.remove(p)


def test_G8_nested_and_zero_credential_rejected():
    """门禁 #8：嵌套 license.token 拦截；token 值为 0/0.0 不再与 False 混同放行。"""
    def nested(cfg):
        cfg["feeds"][0]["sources"][0]["license"]["token"] = "abcd1234"

    p = _write_cfg(nested)
    try:
        load_config(p)
        assert False
    except EnvError as e:
        assert "feed_credential_inline" in str(e) and "license.token" in str(e)
    finally:
        os.remove(p)

    def zeroval(cfg):
        cfg["feeds"][0]["sources"][0]["api_key"] = 0

    p = _write_cfg(zeroval)
    try:
        load_config(p)
        assert False, "api_key=0 旧判定放行（0==False 混同）"
    except EnvError as e:
        assert "feed_credential_inline" in str(e)
    finally:
        os.remove(p)


def test_G9_non_utf8_and_unreadable_env_error():
    """门禁 #9：非 UTF-8 文件 → EnvError(2)，不再逃逸 UnicodeDecodeError。"""
    fd, path = tempfile.mkstemp(suffix=".yaml")
    with os.fdopen(fd, "wb") as f:
        f.write(b"\xff\xfe\x00not-utf8")
    try:
        load_config(path)
        assert False
    except EnvError as e:
        assert "feed_config_invalid" in str(e)
    finally:
        os.remove(path)


def test_G11_check_constraints_enforced():
    """门禁 #11：0008 CHECK 与 field_contract 对齐——非法枚举/负值必须被拒。"""
    con = sqlite3.connect(":memory:")
    con.executescript(open(os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "migrations", "0008_feed.sql"), encoding="utf-8").read())
    try:
        con.execute("INSERT INTO feed_degraded VALUES('f','d',1,'BOGUS','r',NULL,NULL,'t',NULL)")
        assert False, "非法 level 应被 CHECK 拒绝"
    except sqlite3.IntegrityError:
        pass
    try:
        con.execute("INSERT INTO feed_conflict VALUES('f','d','s','A',-0.1,'h','h','t')")
        assert False, "负 diff_pct 应被 CHECK 拒绝"
    except sqlite3.IntegrityError:
        pass
    try:
        con.execute("INSERT INTO feed_conflict (feed,as_of,symbol,kept_source,diff_pct,hash_a,hash_b) "
                    "VALUES('f','d','s','A',0.1,'h','h')")
        assert False, "缺 bar_ts（V27 NOT NULL）应被拒"
    except sqlite3.IntegrityError:
        pass
    try:
        con.execute("INSERT INTO feed_snapshot VALUES('f','1min','ts',NULL,'h',NULL,-1,'m',NULL,'t','sh')")
        assert False, "负 rows 应被 CHECK 拒绝"
    except sqlite3.IntegrityError:
        pass
    try:
        con.execute("INSERT INTO feed_snapshot (feed,freq,bar_close_ts,hash,rows,manifest_json,fetched_at) "
                    "VALUES('f','1min','ts','h',1,'m','t')")
        assert False, "缺 scope_hash（V28 NOT NULL）应被拒"
    except sqlite3.IntegrityError:
        pass


def test_G10_G17_freq_support_dataerror_and_cross_section():
    """门禁 #10/#17：无源支持 freq → DataError(1)；分钟 cross_section → DataError(1)。"""
    from core.context import Bar
    from core.errors import DataError
    from feed.router import FeedMarketReader

    class Only1d(FakeSource):
        def fetch(self, symbols, start, end, freq):
            return [Bar(market=s[0], code=s[1], date="2026-12-17", open=self.price,
                        high=self.price, low=self.price, close=self.price,
                        volume=self.volume, amount_cents=self.amount_cents)
                    for s in symbols]

    cfg = copy.deepcopy(BASE_CFG)
    cfg["feeds"][0]["sources"][0]["freq_support"] = ["1d"]
    cfg["feeds"][0]["sources"][1]["freq_support"] = ["1d"]
    db = _mk_db()
    try:
        r, _ = _router({"A": Only1d(provider="A"), "B": Only1d(provider="B")}, cfg=cfg, db=db)
        try:
            r.bars([("sz", "000001")], "s", "e", "1min")
            assert False, "1min 无源支持应 DataError"
        except DataError as e:
            assert "feed_freq_unsupported" in str(e) and e.code == 1
        rd = FeedMarketReader(base_reader=None, router=r)
        try:
            rd.cross_section("2026-12-17", ["close"], freq="1min")
            assert False
        except DataError as e:
            assert "feed_cross_section_unsupported" in str(e) and e.code == 1
    finally:
        os.remove(db)


def test_G16_snapshot_upsert_refreshes_price():
    """门禁 #16：重跑同键必须刷新 unit_price/version/uri（旧保首写值）。"""
    db = _mk_db()
    sink = SqliteFeedSink(db)
    sink.write_snapshot("bar_1m", "1min", "ts", "v1", "h1", None, 2, "{}", 0.1, "t1", "sc1")
    sink.write_snapshot("bar_1m", "1min", "ts", "v2", "h2", None, 2, "{}", 0.2, "t2", "sc1")
    sink.write_snapshot("bar_1m", "1min", "ts", "v3", "h9", None, 9, "{}", 0.3, "t3", "sc2")  # V28 异 scope 分行
    con = sqlite3.connect(db)
    assert con.execute("SELECT COUNT(*) FROM feed_snapshot").fetchone()[0] == 2, "V28 异 scope 必须分行"
    row = con.execute(
        "SELECT version, hash, unit_price, fetched_at FROM feed_snapshot WHERE scope_hash='sc1'").fetchone()
    sink.close()
    os.remove(db)
    assert row == ("v2", "h2", 0.2, "t2"), row


def test_G19_minute_as_of_caps_rows():
    """门禁 #19：分钟路径 as_of 必须截断（旧整段忽略——PIT 泄漏未来分钟行）。"""
    from feed.router import FeedMarketReader
    db = _mk_db()
    try:
        srcs = _ok_sources(ts=TS1)  # bar 时间戳在 2026-12-17
        r, _ = _router(srcs, db=db)
        rd = FeedMarketReader(base_reader=None, router=r)
        assert len(rd.bars("sz", "000001", "s", "e", "1min", as_of="2026-12-16")) == 0
        assert len(rd.bars("sz", "000001", "s", "e", "1min", as_of="2026-12-17")) == 2
        assert len(rd.bars("sz", "000001", "s", "e", "1min")) == 2   # 实时不截
    finally:
        os.remove(db)


def test_G20_license_and_manifest_propagate():
    """门禁 #20：FeedResult.license 透传双标志；manifest 记 no_raw_display。"""
    db = _mk_db()
    try:
        srcs = _ok_sources()
        r, sink = _router(srcs, db=db)
        res = r.bars([("sz", "000001")], "s", "e", "1min")
        assert res.license == {"no_redistribute": True, "no_raw_display": True}, res.license
        mani = sqlite3.connect(db).execute(
            "SELECT manifest_json FROM feed_snapshot").fetchone()[0]
        assert '"no_raw_display":true' in mani and '"no_redistribute":true' in mani, mani
    finally:
        os.remove(db)


def test_G21_none_branch_conflict_semantics():
    """门禁 #21：双侧缺值不算冲突（旧记 0.0 假冲突行）；单侧缺值恒 2.0 留痕。"""
    from core.context import Bar

    class NoneSide(FakeSource):
        vol = None

        def fetch(self, symbols, start, end, freq):
            return [Bar(market=s[0], code=s[1], date=ts, open=self.price, high=self.price,
                        low=self.price, close=self.price, volume=self.vol,
                        amount_cents=self.amount_cents)
                    for ts in self.bar_ts_list for s in symbols]

    # field_map 不含 volume → 校验层不拦（设计允许省略），None 抵达冲突层
    cfg = copy.deepcopy(BASE_CFG)
    for sc in cfg["feeds"][0]["sources"]:
        del sc["field_map"]["volume"]
    db = _mk_db()
    try:
        a = NoneSide(provider="A", bar_ts_list=TS1)
        b = NoneSide(provider="B", bar_ts_list=TS1)
        r, _ = _router({"A": a, "B": b}, cfg=cfg, db=db)
        res = r.bars([("sz", "000001")], "s", "e", "1min")
        assert "feed_conflict" not in res.degraded_reasons, "双 None 不算冲突"
        assert sqlite3.connect(db).execute(
            "SELECT COUNT(*) FROM feed_conflict").fetchone()[0] == 0
        # 单侧 None：必须按 2.0 记冲突留痕
        a2 = NoneSide(provider="A", bar_ts_list=TS1); a2.vol = 100
        b2 = NoneSide(provider="B", bar_ts_list=TS1); b2.vol = None
        db2 = _mk_db()
        r2, _ = _router({"A": a2, "B": b2}, cfg=cfg, db=db2)
        res2 = r2.bars([("sz", "000001")], "s", "e", "1min")
        assert "feed_conflict" in res2.degraded_reasons
        rows = sqlite3.connect(db2).execute("SELECT diff_pct FROM feed_conflict").fetchall()
        assert rows and all(x[0] == 2.0 for x in rows), rows
        os.remove(db2)
    finally:
        os.remove(db)


def test_P38_backoff_escalates_across_cooling_cycles():
    """门禁 P38：同一源第二轮故障的冷却必须从 2×base 起（旧实现恢复清 _cooling 致恒 base）。"""
    db = _mk_db()
    try:
        clk = Clock(t=1000.0)
        a = FakeSource(provider="A", bar_ts_list=TS1, fail_seq=["429", "429", "429",
                                                                None, None, None,
                                                                "429", "429", "429"])
        b = FakeSource(provider="B", bar_ts_list=TS1)
        r, _ = _router({"A": a, "B": b}, clock=clk, db=db)
        for _ in range(3):                       # 第一轮：连续 3 败 → COOLING base=300s
            r.bars([("sz", "000001")], "s", "e", "1min")
        first = r._backoff["A"]
        assert first == r._cool_base_s, (first, r._cool_base_s)
        clk.t += r._cool_base_s + 1              # 过冷却点
        for _ in range(3):                       # A 恢复健康（探活回序列）
            r.bars([("sz", "000001")], "s", "e", "1min")
        assert "A" not in r._cooling
        clk.t += 1000
        for _ in range(2):                       # 第二轮再攒败
            r.bars([("sz", "000001")], "s", "e", "1min")
        r.bars([("sz", "000001")], "s", "e", "1min")
        assert r._backoff["A"] == 2 * first, (r._backoff["A"], first)  # 旧实现=base
    finally:
        os.remove(db)


def test_P39_P40_credential_gaps_closed():
    """门禁 P39/P40：凭据键带非空容器值直接拒（不再递归放行）；list 与文档级同扫。"""
    def nested_map(cfg):
        cfg["feeds"][0]["sources"][0]["token"] = {"value": "s3cr3t"}

    p = _write_cfg(nested_map)
    try:
        load_config(p)
        assert False, "token:{value:…} 旧路径经递归放行"
    except EnvError as e:
        assert "feed_credential_inline" in str(e)
    finally:
        os.remove(p)

    def list_hdr(cfg):
        cfg["feeds"][0]["sources"][0]["headers"] = [{"api_key": "abcd1234"}]

    p = _write_cfg(list_hdr)
    try:
        load_config(p)
        assert False, "list 内凭据键旧版不扫"
    except EnvError as e:
        assert "feed_credential_inline" in str(e)
    finally:
        os.remove(p)

    def top_level(cfg):
        cfg["api_key"] = "ghp_" + "x" * 22

    p = _write_cfg(top_level)
    try:
        load_config(p)
        assert False, "文档级凭据键旧版不扫（门禁 P40）"
    except EnvError as e:
        assert "feed_credential_inline" in str(e) or "x" * 8 in str(e)
    finally:
        os.remove(p)


def test_H1_empty_primary_falls_over_to_data_source():
    """门禁 H1：主源空响应不得吞掉次源真实数据；全空才按空窗口收口。"""
    class EmptyA(FakeSource):
        def fetch(self, symbols, start, end, freq):
            return []
    db = _mk_db()
    db2 = _mk_db()
    try:
        a = EmptyA(provider="A", bar_ts_list=TS1)
        b = FakeSource(provider="B", bar_ts_list=TS1)
        r, _ = _router({"A": a, "B": b}, db=db)
        res = r.bars([("sz", "000001")], "s", "e", "1min")
        assert res.source == "B" and len(res.bars) == 2, res
        assert res.state == "SECONDARY", res.state
        assert r._fails["A"] == 0            # 空=合法，不计失败连败
        # 全空 → 合法空窗口（返回空、不报错、不冷却）
        a2, b2 = EmptyA(provider="A"), EmptyA(provider="B")
        r2, _ = _router({"A": a2, "B": b2}, db=db2)
        out = r2.bars([("sz", "000001")], "s", "e", "1min")
        assert out.bars == [] and out.state == "PRIMARY"
        assert not r2._cooling
    finally:
        os.remove(db)
        os.remove(db2)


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
