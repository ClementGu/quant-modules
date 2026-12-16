"""run.py 调度器 + limit_rules + sentiment 验收测试（详设 v3.2.6 §6.5 / 协议 v2.8 §11）。"""

import copy
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import AnalyticsStore, DataError, EnvError, SqliteMarketReader
from core.context import Ctx
from core.limit_rules import limit_rules_hash, load_limit_rules, resolve_limit_pct
from core.module import load_module_yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUN_DATE = "2026-12-10"

RULES_YAML = """version: 1
rules:
  - board: main
    is_st: false
    limit_pct: 0.10
    effective_from: "1990-12-19"
  - board: main
    is_st: true
    limit_pct: 0.05
    effective_from: "1990-12-19"
    effective_to: "2026-07-05"
  - board: main
    is_st: true
    limit_pct: 0.10
    effective_from: "2026-07-06"
  - board: gem
    is_st: null
    limit_pct: 0.20
    effective_from: "2020-08-24"
  - board: star
    is_st: null
    limit_pct: 0.20
    effective_from: "2019-07-22"
  - board: bse
    is_st: null
    limit_pct: 0.30
    effective_from: "2021-11-15"
"""


def _weekdays(start, n):
    d = date.fromisoformat(start)
    out = []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _write_limit_rules(tmp):
    path = os.path.join(tmp, "limit_rules.yaml")
    with open(path, "w", encoding="utf-8") as f:
        f.write(RULES_YAML)
    return path


def _write_selector_config(tmp):
    path = os.path.join(tmp, "selector.yaml")
    with open(path, "w", encoding="utf-8") as f:
        f.write("""name: test
version: 1
boards: [main]
exclude_st: false
listed_days_min: 0
exclude_suspended: false
kinds: [stock]
min_amount_cents: null
""")
    return path


def _make_market(tmp, n=3000, calendar=True, run_date=RUN_DATE):
    db = os.path.join(tmp, "market.db")
    conn = sqlite3.connect(db)
    conn.executescript(
        "CREATE TABLE meta_symbol (market TEXT, code TEXT, name TEXT, board TEXT, is_st INTEGER, list_date TEXT);"
        "CREATE TABLE symbol_registry (market TEXT, code TEXT, status TEXT, kind TEXT, first_seen TEXT, last_seen TEXT);"
        "CREATE TABLE daily_kline (market TEXT, code TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount_cents INTEGER);"
        "CREATE TABLE trade_calendar (date TEXT);"
    )
    if calendar:
        for d in _weekdays("2026-11-02", 30) + [run_date]:
            conn.execute("INSERT OR IGNORE INTO trade_calendar VALUES (?)", (d,))
    for i in range(n):
        code = f"{600000 + i:06d}"
        conn.execute("INSERT INTO meta_symbol VALUES ('sh',?,?, 'main', 0, '2020-01-02')", (code, code))
        conn.execute("INSERT INTO symbol_registry VALUES ('sh',?, 'listed', 'stock', '2020-01-02', ?)", (code, run_date))
        conn.execute("INSERT INTO daily_kline VALUES ('sh',?,?, 10, 10.1, 9.9, 10, 100, 100000)", (code, run_date))
    conn.commit()
    conn.close()
    return db


def _make_market_dates(tmp, n, dates):
    """多日期合成 market.db：每个 code 在 dates 的每天都有 bar。"""
    db = os.path.join(tmp, "market.db")
    conn = sqlite3.connect(db)
    conn.executescript(
        "CREATE TABLE meta_symbol (market TEXT, code TEXT, name TEXT, board TEXT, is_st INTEGER, list_date TEXT);"
        "CREATE TABLE symbol_registry (market TEXT, code TEXT, status TEXT, kind TEXT, first_seen TEXT, last_seen TEXT);"
        "CREATE TABLE daily_kline (market TEXT, code TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount_cents INTEGER);"
        "CREATE TABLE trade_calendar (date TEXT);"
    )
    for d in dates:
        conn.execute("INSERT INTO trade_calendar VALUES (?)", (d,))
    for i in range(n):
        code = f"{600000 + i:06d}"
        conn.execute("INSERT INTO meta_symbol VALUES ('sh',?,?, 'main', 0, '2020-01-02')", (code, code))
        conn.execute("INSERT INTO symbol_registry VALUES ('sh',?, 'listed', 'stock', '2020-01-02', ?)", (code, dates[-1]))
        for d in dates:
            conn.execute("INSERT INTO daily_kline VALUES ('sh',?,?, 10, 10, 10, 10, 100, 100000)", (code, d))
    conn.commit()
    conn.close()
    return db


def _dip_db(tmp, name, vol_last=50.0):
    """单代码回踩票 fixture（22 根 bar），最后一天量可调（缩量 50 → 产信号，放量 100 → 不产）。"""
    db = os.path.join(tmp, name)
    conn = sqlite3.connect(db)
    conn.executescript(
        "CREATE TABLE meta_symbol (market TEXT, code TEXT, name TEXT, board TEXT, is_st INTEGER, list_date TEXT);"
        "CREATE TABLE symbol_registry (market TEXT, code TEXT, status TEXT, kind TEXT, first_seen TEXT, last_seen TEXT);"
        "CREATE TABLE daily_kline (market TEXT, code TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount_cents INTEGER);"
        "CREATE TABLE trade_calendar (date TEXT);"
    )
    days = _weekdays("2024-01-02", 22)
    for d in days:
        conn.execute("INSERT INTO trade_calendar VALUES (?)", (d,))
    conn.execute("INSERT INTO meta_symbol VALUES ('sh','600000','x','main',0,'2023-01-04')")
    conn.execute("INSERT INTO symbol_registry VALUES ('sh','600000','listed','stock','2023-01-04',?)", (days[-1],))
    for i, d in enumerate(days):
        if i < 2:
            c, v = 10.0, 100.0
        elif i < 16:
            c, v = 10.0 + 1.6 * (i - 2) / 13.0, 100.0
        else:
            c, v = 11.6 - 0.46 * (i - 15) / 6.0, 50.0
        if i == len(days) - 1:
            v = vol_last
        conn.execute("INSERT INTO daily_kline VALUES (?,?,?,?,?,?,?,?,?)",
                     ("sh", "600000", d, c, c, c, c, v, 100000))
    conn.commit()
    conn.close()
    return db


def _run_py(tmp, db, adb, extra=None):
    sel = _write_selector_config(tmp)
    rules = _write_limit_rules(tmp)
    cmd = [sys.executable, os.path.join(ROOT, "scripts", "run.py"),
           "--market-db", db, "--analytics-db", adb, "--date", RUN_DATE,
           "--selector-config", sel, "--limit-rules", rules, "--code-version", "test-code-version"]
    if extra:
        cmd += extra
    return subprocess.run(cmd, capture_output=True, text=True, cwd=ROOT)


# ---------------- AnalyticsStore 调度器辅助方法 ----------------

def test_allocate_run_id_seq():
    with tempfile.TemporaryDirectory() as tmp:
        st = AnalyticsStore(os.path.join(tmp, "analytics.db"))
        try:
            r1 = st.allocate_run_id(RUN_DATE)
            assert r1 == f"{RUN_DATE}-0001"
            # seq 基于「已落库 run 的 MAX+1」：落库后同 as_of 递增，不同 as_of 从 1 起
            st.write_run(r1, "v", "ph", "ch", "uh", "lh", RUN_DATE, RUN_DATE, "cf", "ok", "[]", "s", "f")
            assert st.allocate_run_id(RUN_DATE) == f"{RUN_DATE}-0002"
            assert st.allocate_run_id("2026-12-11") == "2026-12-11-0001"
        finally:
            st.close()


def test_read_phase_missing_gate_error():
    with tempfile.TemporaryDirectory() as tmp:
        st = AnalyticsStore(os.path.join(tmp, "analytics.db"))
        try:
            try:
                st.read_phase("r", RUN_DATE)
                assert False, "无 sig_phase 行应 EnvError gate_phase_missing"
            except EnvError as e:
                assert e.code == 2 and "gate_phase_missing" in str(e)
        finally:
            st.close()


def test_read_phase_ok():
    with tempfile.TemporaryDirectory() as tmp:
        st = AnalyticsStore(os.path.join(tmp, "analytics.db"))
        try:
            st.write_phase("r", RUN_DATE, "normal", "ih", "{}")
            assert st.read_phase("r", RUN_DATE) == "normal"
        finally:
            st.close()


def test_cleanup_orphans():
    with tempfile.TemporaryDirectory() as tmp:
        st = AnalyticsStore(os.path.join(tmp, "analytics.db"))
        try:
            st.write_phase("orphan", RUN_DATE, "normal", "ih", "{}")
            st.write_module_run("orphan", "sentiment", "ok", 1, "1d", "1d", 0)
            n = st.cleanup_orphans()
            assert n == 2
            assert st.cleanup_orphans() == 0
        finally:
            st.close()


# ---------------- limit_rules ----------------

def test_limit_rules_hash_file_bytes():
    with tempfile.TemporaryDirectory() as tmp:
        p = _write_limit_rules(tmp)
        raw = open(p, "rb").read()
        assert limit_rules_hash(raw) == limit_rules_hash(raw)
        assert len(limit_rules_hash(raw)) == 64


def test_resolve_limit_pct_effective_from():
    data = load_limit_rules(_write_limit_rules(tempfile.mkdtemp()))
    rules = data["rules"]
    # 主板 ST：< 2026-07-06 取 5%，>= 2026-07-06 取 10%
    assert resolve_limit_pct(rules, "main", True, "2026-07-05") == 0.05
    assert resolve_limit_pct(rules, "main", True, "2026-07-06") == 0.10
    # 主板非 ST：恒 10%
    assert resolve_limit_pct(rules, "main", False, "2024-01-01") == 0.10
    # gem/star/bse 不因 is_st 变档
    assert resolve_limit_pct(rules, "gem", True, "2026-01-01") == 0.20
    assert resolve_limit_pct(rules, "star", False, "2026-01-01") == 0.20
    assert resolve_limit_pct(rules, "bse", True, "2026-01-01") == 0.30


# ---------------- sentiment 五阶段 ----------------

def _sentiment_module():
    cfg = load_module_yaml(os.path.join(ROOT, "modules", "sentiment", "module.yaml"))
    from modules.sentiment.impl import Module
    return Module(cfg)


def _stage(mod, limit_up, advance, zhaban, max_board, prev=None):
    i = 19
    q = {
        "limit_up": limit_up,
        "advance": advance,
        "zhaban": zhaban,
        "max_board": max_board,
    }
    return mod._determine_stage(i, q, 20, mod.config.params["thresholds"], prev)


def test_sentiment_five_stages():
    mod = _sentiment_module()
    n = 20
    # climax: lu_pct=1.0, adv_pct=1.0, zhaban>=0.40
    assert _stage(mod, [1]*19 + [100], [0.1]*19 + [1.0], [0.5]*n, [0]*n) == "climax"
    # ferment: lu_pct=1.0, max_board>=3, adv_pct=0.6（<0.80 不触发 climax）, zhaban=0
    assert _stage(mod, [1]*19 + [10], [0.9]*8 + [0.5]*12, [0.0]*n, [3]*n) == "ferment"
    # cold: lu_pct<=0.20, adv_pct<=0.25
    assert _stage(mod, [10]*16 + [1]*4, [0.9]*15 + [0.1]*5, [0.0]*n, [0]*n) == "cold"
    # recede: prev=climax, lu drop>=30%（平滑后）, zhaban>=0.35
    assert _stage(mod, [1]*18 + [100, 60], [0.9]*8 + [0.5]*12, [0.4]*n, [0]*n, prev="climax") == "recede"
    # normal: 其余
    assert _stage(mod, [10]*10 + [5]*10, [0.9]*10 + [0.3]*10, [0.1]*n, [0]*n) == "normal"


def _small_market(tmp, board="main", run_date=RUN_DATE):
    db = os.path.join(tmp, "market.db")
    conn = sqlite3.connect(db)
    conn.executescript(
        "CREATE TABLE meta_symbol (market TEXT, code TEXT, name TEXT, board TEXT, is_st INTEGER, list_date TEXT);"
        "CREATE TABLE symbol_registry (market TEXT, code TEXT, status TEXT, kind TEXT, first_seen TEXT, last_seen TEXT);"
        "CREATE TABLE daily_kline (market TEXT, code TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount_cents INTEGER);"
        "CREATE TABLE trade_calendar (date TEXT);"
    )
    days = _weekdays("2026-11-02", 30)
    for d in days:
        conn.execute("INSERT OR IGNORE INTO trade_calendar VALUES (?)", (d,))
    for market, code in (("sh", "600000"), ("sh", "600001"), ("sh", "600002")):
        conn.execute("INSERT INTO meta_symbol VALUES (?,?,?,?,0,'2020-01-02')", (market, code, code, board))
        conn.execute("INSERT INTO symbol_registry VALUES (?,?, 'listed', 'stock', '2020-01-02', ?)", (market, code, days[-1]))
        for i, d in enumerate(days):
            c = 10.0 + 0.01 * i
            conn.execute("INSERT INTO daily_kline VALUES (?,?,?,?,?,?,?,?,?)",
                         (market, code, d, c, c * 1.05, c * 0.99, c, 100.0, 100000))
    conn.commit()
    conn.close()
    return db


def test_sentiment_backtest_st_approximated():
    # as_of < data_as_of（历史回溯）→ 主板票按 10% 近似，degraded 含 limit_pct_st_approximated
    with tempfile.TemporaryDirectory() as tmp:
        db = _small_market(tmp)
        rules = load_limit_rules(_write_limit_rules(tmp))["rules"]
        cfg = load_module_yaml(os.path.join(ROOT, "modules", "sentiment", "module.yaml"))
        from modules.sentiment.impl import Module
        reader = SqliteMarketReader(db)
        try:
            ctx = Ctx(date="2026-11-20", as_of="2026-11-20", freq="1d", clock="",
                      market=reader, universe=[("sh", "600000"), ("sh", "600001"), ("sh", "600002")],
                      params={"limit_pct_by_board": rules}, logger=None, cache=None)
            Module(cfg).run(ctx)
            assert "limit_pct_st_approximated" in ctx.degraded_reasons
        finally:
            reader.close()


# ---------------- run.py 端到端 ----------------

def test_run_dq_fail_exit1():
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_market(tmp, n=10)  # < 3000 → DQ-1 失败 exit 1
        adb = os.path.join(tmp, "analytics.db")
        p = _run_py(tmp, db, adb)
        assert p.returncode == 1, p.stderr
        assert "DQ-1" in p.stderr


def test_run_limit_rules_missing_exit2():
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_market(tmp, n=3000)
        adb = os.path.join(tmp, "analytics.db")
        sel = _write_selector_config(tmp)
        p = subprocess.run(
            [sys.executable, os.path.join(ROOT, "scripts", "run.py"),
             "--market-db", db, "--analytics-db", adb, "--date", RUN_DATE,
             "--selector-config", sel, "--limit-rules", os.path.join(tmp, "nope.yaml")],
            capture_output=True, text=True, cwd=ROOT)
        assert p.returncode == 2, p.stderr
        assert "limit_rules.yaml" in p.stderr


def test_run_determinism_and_run_id():
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_market(tmp, n=3000)
        adb = os.path.join(tmp, "analytics.db")
        p1 = _run_py(tmp, db, adb)
        assert p1.returncode == 0, p1.stderr
        out1 = json.loads(p1.stdout)
        assert out1["run_id"].startswith(f"{RUN_DATE}-")

        p2 = _run_py(tmp, db, adb)
        assert p2.returncode == 0, p2.stderr
        out2 = json.loads(p2.stdout)

        assert out1["run_id"] != out2["run_id"]
        assert out1["as_of"] == out2["as_of"] == RUN_DATE
        assert out1["data_as_of"] == out2["data_as_of"] == RUN_DATE

        conn = sqlite3.connect(adb)
        cols = "run_params_hash, universe_hash, limit_rules_hash, as_of, combo_hash"
        r1 = conn.execute(f"SELECT {cols} FROM sig_run WHERE run_id=?", (out1["run_id"],)).fetchone()
        r2 = conn.execute(f"SELECT {cols} FROM sig_run WHERE run_id=?", (out2["run_id"],)).fetchone()
        conn.close()
        assert r1 == r2, "同五元组且同 --date 且同 as_of 重跑 run 复现键必须一致"


def test_run_calendar_empty_degraded():
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_market(tmp, n=3000, calendar=False)
        adb = os.path.join(tmp, "analytics.db")
        p = _run_py(tmp, db, adb)
        assert p.returncode == 0, p.stderr
        out = json.loads(p.stdout)
        assert out["status"] == "degraded"
        assert "calendar_missing" in out["degraded_reasons"]


def test_run_orphan_cleanup_end_to_end():
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_market(tmp, n=3000)
        adb = os.path.join(tmp, "analytics.db")
        # 预造孤儿
        st = AnalyticsStore(adb)
        st.write_phase("orphan", RUN_DATE, "normal", "ih", "{}")
        st.write_module_run("orphan", "sentiment", "ok", 1, "1d", "1d", 0)
        st.close()

        p = _run_py(tmp, db, adb)
        assert p.returncode == 0, p.stderr

        st = AnalyticsStore(adb)
        try:
            orphan_phase = st.conn.execute("SELECT COUNT(*) FROM sig_phase WHERE run_id='orphan'").fetchone()[0]
            assert orphan_phase == 0
            audit = st.conn.execute(
                "SELECT detail_json FROM audit_log WHERE action='orphan_cleanup'").fetchone()
            assert audit is not None
            detail = json.loads(audit["detail_json"])
            assert detail.get("rows") == 2
        finally:
            st.close()


def test_run_gate_phase_missing():
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_market(tmp, n=3000)
        adb = os.path.join(tmp, "analytics.db")
        p = _run_py(tmp, db, adb)
        assert p.returncode == 0, p.stderr
        run_id = json.loads(p.stdout)["run_id"]

        conn = sqlite3.connect(adb)
        conn.execute("DELETE FROM sig_phase WHERE run_id=?", (run_id,))
        conn.commit()
        conn.close()

        st = AnalyticsStore(adb)
        try:
            try:
                st.read_phase(run_id, RUN_DATE)
                assert False, "删 sig_phase 行后 gate 读表应 EnvError gate_phase_missing"
            except EnvError as e:
                assert e.code == 2 and "gate_phase_missing" in str(e)
        finally:
            st.close()


def test_run_gate_blocked_landing():
    # C-v3.2.9-2 / §6.5-14：gate 阻断 → sig_combo 0 行 + audit_log combo_gate_blocked + stdout gate_blocked=true
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_market(tmp, n=3000)
        adb = os.path.join(tmp, "analytics.db")
        # 自定义 combo 目录：gate.allow 不含 "normal"（默认行情 phase=normal）→ 必然阻断
        combo_dir = os.path.join(tmp, "combos")
        os.makedirs(combo_dir)
        with open(os.path.join(combo_dir, "dip_with_gate.yaml"), "w", encoding="utf-8") as f:
            f.write("""combo_id: dip_with_gate
gate:
  from: sentiment.phase
  allow: [cold, climax]
nodes:
  - op: parallel
    of: [dip]
output:
  top_n: 10
  min_confidence: 0.0
""")
        p = _run_py(tmp, db, adb, extra=["--combo-dir", combo_dir])
        assert p.returncode == 0, p.stderr
        out = json.loads(p.stdout)
        combos = {c["combo_id"]: c for c in out["combos"]}
        dip = combos["dip_with_gate"]
        assert dip["gate_blocked"] is True
        assert dip["phase"] == "normal"
        assert "gate_blocked" not in out["degraded_reasons"]

        conn = sqlite3.connect(adb)
        n_combo = conn.execute(
            "SELECT COUNT(*) FROM sig_combo WHERE combo_id='dip_with_gate'").fetchone()[0]
        rows = conn.execute(
            "SELECT detail_json FROM audit_log WHERE action='combo_gate_blocked'").fetchall()
        conn.close()
        assert n_combo == 0
        assert len(rows) == 1
        detail = json.loads(rows[0][0])
        assert detail["combo_id"] == "dip_with_gate"
        assert detail["phase"] == "normal"
        assert detail["allow"] == ["cold", "climax"]


def test_audit_log_multi_gate_block_no_pk_collision():
    # 0002 后 audit_log PK 为自增代理键 id：多 combo 同 tick 阻断（同 ts/actor/action）各自落独立行、不撞 PK
    with tempfile.TemporaryDirectory() as tmp:
        st = AnalyticsStore(os.path.join(tmp, "analytics.db"), clock=lambda: "2026-12-10T00:00:00+00:00")
        try:
            st.write_audit("run", "combo_gate_blocked", "c1", '{"combo_id":"c1"}')
            st.write_audit("run", "combo_gate_blocked", "c2", '{"combo_id":"c2"}')
            n = st.conn.execute(
                "SELECT COUNT(*) FROM audit_log WHERE action='combo_gate_blocked'").fetchone()[0]
            assert n == 2
        finally:
            st.close()


def test_allocate_run_id_concurrent():
    import threading
    with tempfile.TemporaryDirectory() as tmp:
        db = os.path.join(tmp, "analytics.db")
        st = AnalyticsStore(db)
        results = []
        lock = threading.Lock()

        def worker():
            r = st.allocate_run_id(RUN_DATE)
            with lock:
                results.append(r)

        ts = [threading.Thread(target=worker) for _ in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        st.close()
        assert sorted(results) == [f"{RUN_DATE}-0001", f"{RUN_DATE}-0002"]


def test_run_as_of_resolved():
    dates = ["2026-12-09", "2026-12-10"]
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_market_dates(tmp, 3000, dates)
        adb = os.path.join(tmp, "analytics.db")
        sel = _write_selector_config(tmp)
        rules = _write_limit_rules(tmp)
        p = subprocess.run(
            [sys.executable, os.path.join(ROOT, "scripts", "run.py"),
             "--market-db", db, "--analytics-db", adb, "--date", "2026-12-09", "--as-of", "2026-12-10",
             "--selector-config", sel, "--limit-rules", rules, "--code-version", "test-code-version"],
            capture_output=True, text=True, cwd=ROOT)
        assert p.returncode == 0, p.stderr
        out = json.loads(p.stdout)
        assert out["as_of"] == "2026-12-10"
        assert out["run_id"].startswith("2026-12-10-")
        conn = sqlite3.connect(adb)
        row = conn.execute("SELECT as_of FROM sig_run WHERE run_id=?", (out["run_id"],)).fetchone()
        conn.close()
        assert row[0] == "2026-12-10"


def test_sentiment_no_zhaban_unavailable_normal():
    with tempfile.TemporaryDirectory() as tmp:
        db = _small_market(tmp)
        rules = load_limit_rules(_write_limit_rules(tmp))["rules"]
        cfg = load_module_yaml(os.path.join(ROOT, "modules", "sentiment", "module.yaml"))
        from modules.sentiment.impl import Module
        reader = SqliteMarketReader(db)
        try:
            ctx = Ctx(date=reader.data_as_of, as_of=None, freq="1d", clock="",
                      market=reader, universe=[("sh", "600000"), ("sh", "600001"), ("sh", "600002")],
                      params={"limit_pct_by_board": rules}, logger=None, cache=None)
            Module(cfg).run(ctx)
            assert "zhaban_unavailable" not in ctx.degraded_reasons
        finally:
            reader.close()


def test_run_determinism_full_tables():
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_market(tmp, n=3000)
        adb = os.path.join(tmp, "analytics.db")
        p1 = _run_py(tmp, db, adb)
        p2 = _run_py(tmp, db, adb)
        assert p1.returncode == 0 and p2.returncode == 0, (p1.stderr, p2.stderr)
        rid1 = json.loads(p1.stdout)["run_id"]
        rid2 = json.loads(p2.stdout)["run_id"]
        assert rid1 != rid2
        conn = sqlite3.connect(adb)

        def state(rid):
            def q(sql):
                return [tuple(r) for r in conn.execute(sql, (rid,))]
            return {
                "sig_run": q("SELECT code_version, run_params_hash, combo_hash, universe_hash, limit_rules_hash, data_as_of, as_of, config_hash, status, degraded_reasons_json FROM sig_run WHERE run_id=?"),
                "sig": q("SELECT module_id, params_hash, market, code, date, direction, score, confidence, reason, ttl_days, tags_json, as_of, inputs_hash, trace_json FROM sig WHERE run_id=?"),
                "sig_phase": q("SELECT date, phase, inputs_hash, thresholds_json FROM sig_phase WHERE run_id=?"),
                "module_run": q("SELECT module_id, status, min_freq, used_freq, partial FROM module_run WHERE run_id=? ORDER BY module_id"),
                "sig_combo": q("SELECT combo_id, market, code, date, direction, score, confidence, trace_json FROM sig_combo WHERE run_id=? ORDER BY combo_id, market, code"),
                "universe_audit": q("SELECT rules_hash, data_as_of, pool_hash, pool_count, counts_json FROM universe_audit WHERE run_id=?"),
                "universe_pool": q("SELECT market, code FROM universe_pool WHERE run_id=? ORDER BY market, code"),
            }

        assert state(rid1) == state(rid2)
        conn.close()


def test_dip_data_sensitivity():
    cfg = load_module_yaml(os.path.join(ROOT, "modules", "dip", "module.yaml"))
    from modules.dip.impl import Module

    def run(db):
        reader = SqliteMarketReader(db)
        try:
            ctx = Ctx(date=reader.data_as_of, as_of=None, freq="1d", clock="", market=reader,
                      universe=[("sh", "600000")], params={}, logger=None, cache=None)
            return Module(cfg).run(ctx)
        finally:
            reader.close()

    with tempfile.TemporaryDirectory() as tmp:
        s1 = run(_dip_db(tmp, "a.db", vol_last=50.0))
        s2 = run(_dip_db(tmp, "b.db", vol_last=100.0))
        assert len(s1) == 1
        assert s1 != s2, "改 1 根 bar（量）后 dip 输出必须变化"


def test_dip_universe_order_independent():
    cfg = load_module_yaml(os.path.join(ROOT, "modules", "dip", "module.yaml"))
    from modules.dip.impl import Module

    def run(universe):
        reader = SqliteMarketReader(_dip_db(tempfile.mkdtemp(), "x.db", vol_last=50.0))
        try:
            ctx = Ctx(date=reader.data_as_of, as_of=None, freq="1d", clock="", market=reader,
                      universe=universe, params={}, logger=None, cache=None)
            return sorted(Module(cfg).run(ctx), key=lambda s: (s.market, s.code))
        finally:
            reader.close()

    u = [("sh", "600000")]
    assert run(u) == run(u[::-1])


def test_limit_rules_validation():
    with tempfile.TemporaryDirectory() as tmp:
        bad = os.path.join(tmp, "bad.yaml")
        with open(bad, "w", encoding="utf-8") as f:
            f.write("""version: 1
rules:
  - board: main
    is_st: false
    limit_pct: 1.5
    effective_from: "1990-12-19"
""")
        try:
            load_limit_rules(bad)
            assert False, "limit_pct 越界应 EnvError"
        except EnvError:
            pass
        bad2 = os.path.join(tmp, "bad2.yaml")
        with open(bad2, "w", encoding="utf-8") as f:
            f.write("""version: 1
rules:
  - board: main
    is_st: false
    limit_pct: 0.10
""")
        try:
            load_limit_rules(bad2)
            assert False, "缺 effective_from 应 EnvError"
        except EnvError:
            pass


def test_sentiment_thresholds_override():
    # C-v3.2.9-3：单一真相源 = params_schema，加载时覆盖 thresholds 同名键（thresholds_json 落最终值）
    from modules.sentiment.impl import Module
    cfg = load_module_yaml(os.path.join(ROOT, "modules", "sentiment", "module.yaml"))
    assert int(cfg.params["smooth"]) == int(cfg.params["thresholds"]["smooth"])
    assert int(cfg.params["pct_window"]) == int(cfg.params["thresholds"]["pct_window"])
    Module(cfg)  # 默认一致，不抛

    # 把 params_schema.smooth 改成 5（thresholds.smooth 仍 3）→ 加载覆盖为 5，不再抛 config_mismatch
    src = open(os.path.join(ROOT, "modules", "sentiment", "module.yaml"), encoding="utf-8").read()
    src = src.replace("smooth: {type: int, default: 3}", "smooth: {type: int, default: 5}")
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "module.yaml")
        open(path, "w", encoding="utf-8").write(src)
        cfg2 = load_module_yaml(path)
        assert cfg2.params["smooth"] == 5
        assert cfg2.params["thresholds"]["smooth"] == 5   # 覆盖后最终值
        Module(cfg2)  # 不再抛 config_mismatch


def test_dip_invalid_pullback_band():
    import copy
    from core import DataError
    from modules.dip.impl import Module
    cfg = load_module_yaml(os.path.join(ROOT, "modules", "dip", "module.yaml"))
    cfg2 = copy.deepcopy(cfg)
    cfg2.params["pullback_band"] = [0.06, 0.06]  # 两端相等 → band_half 0
    try:
        Module(cfg2)
        assert False, "pullback_band 两端相等应 DataError invalid_param"
    except DataError as e:
        assert "invalid_param" in str(e)


def test_dip_param_guards():
    """门禁提示：vol_ratio_max 作除数 / ma_ref 作窗口，须在 init 时拒绝非正值。"""
    from modules.dip.impl import Module
    cfg = load_module_yaml(os.path.join(ROOT, "modules", "dip", "module.yaml"))
    for key, bad in (("vol_ratio_max", 0), ("vol_ratio_max", -1), ("ma_ref", 0), ("ma_ref", -3)):
        c = copy.deepcopy(cfg)
        c.params[key] = bad
        try:
            Module(c)
            assert False, f"{key}={bad!r} 应 DataError invalid_param"
        except DataError as e:
            assert "invalid_param" in str(e)


# ---------------- C-v3.2.10-1 run_seq 租约：cleanup_orphans 不得删在跑 run ----------------

def _lease_state(st, run_id):
    as_of, seq = run_id.rsplit("-", 1)
    return st._conn.execute(
        "SELECT state, lease_until FROM run_seq WHERE as_of=? AND seq=?", (as_of, int(seq))
    ).fetchone()


def test_cleanup_orphans_keeps_inflight_rows_with_lease():
    """门禁 high 回归：run A 在 3.5 已落 sig_phase/module_run、5 未写 sig_run；并发 run B 到步骤 0
    调 cleanup_orphans —— A 的行必须保留（A 持 open 租约）。"""
    with tempfile.TemporaryDirectory() as tmp:
        st = AnalyticsStore(os.path.join(tmp, "analytics.db"))
        try:
            run_a = st.allocate_run_id(RUN_DATE)  # step 3.3 占位即持租约
            assert run_a == f"{RUN_DATE}-0001"
            st.write_phase(run_a, RUN_DATE, "normal", "ih", "{}")       # step 3.5
            st.write_module_run(run_a, "sentiment", "ok", 1, "1d", "1d", 0)
            assert st.cleanup_orphans() == 0                            # 并发 run B 的 step 0
            assert st._conn.execute("SELECT COUNT(*) FROM sig_phase WHERE run_id=?", (run_a,)).fetchone()[0] == 1
            assert st._conn.execute("SELECT COUNT(*) FROM module_run WHERE run_id=?", (run_a,)).fetchone()[0] == 1
            # 完成：write_run_bundle 同事务关租约，行因 sig_run 存在而保留
            st.write_run_bundle(run_a, "v1", "rph", "ch", "uh", "lh", RUN_DATE, RUN_DATE, "cfg",
                                "ok", "[]", "t0", "t1", [], [], [], "ph", 0, "{}", [])
            assert _lease_state(st, run_a)[0] == "closed"
            assert st.cleanup_orphans() == 0
            assert st._conn.execute("SELECT COUNT(*) FROM sig_phase WHERE run_id=?", (run_a,)).fetchone()[0] == 1
        finally:
            st.close()


def test_cleanup_orphans_removes_expired_lease_rows():
    """R3-C 兜底：硬崩溃的 run 租约过期后，其残留行仍须被清（不能因租约模型而永不清理）。"""
    t0 = "2026-12-10T00:00:00+00:00"
    with tempfile.TemporaryDirectory() as tmp:
        st = AnalyticsStore(os.path.join(tmp, "analytics.db"), clock=lambda: t0)
        try:
            run_a = st.allocate_run_id(RUN_DATE)
            st.write_phase(run_a, RUN_DATE, "normal", "ih", "{}")
            st.write_module_run(run_a, "sentiment", "ok", 1, "1d", "1d", 0)
            # 时间推进越过租约（默认 1800s）
            st._clock = lambda: "2026-12-10T01:00:00+00:00"
            assert st.cleanup_orphans() == 2
            assert _lease_state(st, run_a)[0] == "closed"
        finally:
            st.close()


def test_abandon_run_removes_inflight_rows_and_closes_lease():
    """run.py 在 3.5 之后失败 → abandon_run 立即删本 run 行并关租约（不等过期）。"""
    with tempfile.TemporaryDirectory() as tmp:
        st = AnalyticsStore(os.path.join(tmp, "analytics.db"))
        try:
            run_a = st.allocate_run_id(RUN_DATE)
            st.write_phase(run_a, RUN_DATE, "normal", "ih", "{}")
            st.write_module_run(run_a, "sentiment", "ok", 1, "1d", "1d", 0)
            assert st.abandon_run(run_a, RUN_DATE) == 2
            assert st._conn.execute("SELECT COUNT(*) FROM sig_phase WHERE run_id=?", (run_a,)).fetchone()[0] == 0
            assert _lease_state(st, run_a)[0] == "closed"
            assert st.abandon_run(run_a, RUN_DATE) == 0  # 幂等
        finally:
            st.close()


def test_run_failure_after_3_5_leaves_no_orphans():
    """端到端：run.py 在 3.5 之后（4b combo 校验失败）→ 行被 abandon、租约关闭、sig_run 无该 run。"""
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_market(tmp, n=3000)
        adb = os.path.join(tmp, "analytics.db")
        bad_combo = os.path.join(tmp, "bad_combos")
        os.makedirs(bad_combo)
        with open(os.path.join(bad_combo, "bad.yaml"), "w", encoding="utf-8") as f:
            f.write("combo_id: bad\nnodes:\n  - op: intersect\n    of: [trend]\n")  # intersect 单模块 → DataError
        p = _run_py(tmp, db, adb, extra=["--combo-dir", bad_combo])
        assert p.returncode == 1 and "invalid_combo_config" in p.stderr, (p.returncode, p.stderr)  # DataError→1
        st = AnalyticsStore(adb)
        try:
            n_sig_run = st._conn.execute("SELECT COUNT(*) FROM sig_run WHERE run_id LIKE ?", (RUN_DATE + "-%",)).fetchone()[0]
            n_phase = st._conn.execute("SELECT COUNT(*) FROM sig_phase WHERE run_id LIKE ?", (RUN_DATE + "-%",)).fetchone()[0]
            n_open = st._conn.execute("SELECT COUNT(*) FROM run_seq WHERE state='open'").fetchone()[0]
            n_seq = st._conn.execute("SELECT COUNT(*) FROM run_seq WHERE as_of=?", (RUN_DATE,)).fetchone()[0]
            assert n_seq == 1, "run_id 已分配（证明失败发生在 3.3 之后）"
            assert n_sig_run == 0 and n_phase == 0 and n_open == 0, (n_sig_run, n_phase, n_open)
        finally:
            st.close()


# ---------------- 门禁提示：sentiment 分位窗口不足 / limit_rules 日期归一·重复·tie-break ----------------

def test_sentiment_pct_window_insufficient_not_climax():
    """i==0 单元素窗口原本 pct_rank 恒 1.0 → climax 假命中；窗口不足时三条分位规则均不判。"""
    mod = _sentiment_module()
    n = 20
    q = {"limit_up": [100] * n, "advance": [1.0] * n, "zhaban": [0.5] * n, "max_board": [5] * n}
    # 同样数据、窗口满 → climax；pct_ready=False → 不以分位命中（zhaban 0.5≥0.35 走 recede 需 prev=climax，故 normal）
    assert mod._determine_stage(19, q, 20, mod.config.params["thresholds"], None, True) == "climax"
    assert mod._determine_stage(19, q, 20, mod.config.params["thresholds"], None, False) == "normal"
    assert mod._determine_stage(0, q, 20, mod.config.params["thresholds"], None, True) == "normal"


def test_sentiment_pct_window_insufficient_degraded():
    """交易日不足 pct_window 根 → mark_degraded("pct_window_insufficient")，不静默。"""
    with tempfile.TemporaryDirectory() as tmp:
        db = _small_market(tmp)
        conn = sqlite3.connect(db)
        keep = [r[0] for r in conn.execute("SELECT DISTINCT date FROM daily_kline ORDER BY date DESC LIMIT 10")]
        conn.executemany("DELETE FROM trade_calendar WHERE date=?", [(d,) for d in
                         [r[0] for r in conn.execute("SELECT date FROM trade_calendar")] if d not in keep])
        conn.executemany("DELETE FROM daily_kline WHERE date=?", [(d,) for d in
                         [r[0] for r in conn.execute("SELECT DISTINCT date FROM daily_kline")] if d not in keep])
        conn.commit()
        conn.close()
        rules = load_limit_rules(_write_limit_rules(tmp))["rules"]
        cfg = load_module_yaml(os.path.join(ROOT, "modules", "sentiment", "module.yaml"))
        from modules.sentiment.impl import Module
        reader = SqliteMarketReader(db)
        try:
            ctx = Ctx(date=RUN_DATE, as_of=RUN_DATE, freq="1d", clock="", market=reader,
                      universe=[("sh", "600000"), ("sh", "600001"), ("sh", "600002")],
                      params={"limit_pct_by_board": rules}, logger=None, cache=None)
            Module(cfg).run(ctx)
            assert "pct_window_insufficient" in ctx.degraded_reasons
        finally:
            reader.close()


def test_limit_rules_unquoted_date_normalized():
    """yaml 隐式解析出的 datetime.date 必须归一为字符串，否则与 str date 比较失效（永命中旧档）。"""
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "limit_rules.yaml")
        with open(path, "w", encoding="utf-8") as f:
            f.write("version: t\nrules:\n"
                    "  - board: main\n    is_st: false\n    effective_from: 2020-01-01\n    limit_pct: 0.10\n"
                    "  - board: main\n    is_st: false\n    effective_from: 2026-07-01\n    limit_pct: 0.20\n")
        rules = load_limit_rules(path)["rules"]
        assert all(isinstance(r["effective_from"], str) for r in rules)
        assert resolve_limit_pct(rules, "main", False, "2026-12-10") == 0.20
        assert resolve_limit_pct(rules, "main", False, "2026-01-10") == 0.10


def test_limit_rules_duplicate_rejected_and_tie_break_deterministic():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "limit_rules.yaml")
        with open(path, "w", encoding="utf-8") as f:
            f.write("version: t\nrules:\n"
                    "  - board: main\n    effective_from: 2020-01-01\n    limit_pct: 0.10\n"
                    "  - board: main\n    effective_from: 2020-01-01\n    limit_pct: 0.20\n")
        try:
            load_limit_rules(path)
            assert False, "同 (board,is_st,effective_from) 重复应 EnvError"
        except EnvError as e:
            assert "重复" in str(e)
    # tie-break：同 effective_from 下 is_st 精确匹配优先于通配，与书写顺序无关
    a = [{"board": "main", "is_st": None, "effective_from": "2020-01-01", "limit_pct": 0.10},
         {"board": "main", "is_st": True, "effective_from": "2020-01-01", "limit_pct": 0.05}]
    b = list(reversed(a))
    assert resolve_limit_pct(a, "main", True, "2026-12-10") == 0.05
    assert resolve_limit_pct(b, "main", True, "2026-12-10") == 0.05
    assert resolve_limit_pct(a, "main", False, "2026-12-10") == 0.10


def test_run_weighted_combo_end_to_end():
    """门禁 high 端到端：合法 weighted combo 经 run.py 全链路可达，sig_combo 落行。"""
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_market(tmp, n=3000)
        adb = os.path.join(tmp, "analytics.db")
        cdir = os.path.join(tmp, "combos")
        os.makedirs(cdir)
        with open(os.path.join(cdir, "w.yaml"), "w", encoding="utf-8") as f:
            f.write("combo_id: weighted_e2e\nnodes:\n  - op: weighted\n    of: {trend: 0.6, dip: 0.4}\n"
                    "output: {top_n: 10}\n")
        p = _run_py(tmp, db, adb, extra=["--combo-dir", cdir])
        # 修复前：run_combo 对合法 weighted 抛 invalid_combo_config → exit 1；修复后全链路可达、exit 0
        assert p.returncode == 0, (p.returncode, p.stderr)
        assert "invalid_combo_config" not in p.stderr
        combos = json.loads(p.stdout)["combos"]
        assert [c["combo_id"] for c in combos] == ["weighted_e2e"] and combos[0]["gate_blocked"] is False


def test_run_non_quant_error_after_3_5_also_abandons():
    """门禁提示：3.5 之后的非 QuantError（如 combo yaml 解析错）同样 abandon，不残留行、不留 open 租约。"""
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_market(tmp, n=3000)
        adb = os.path.join(tmp, "analytics.db")
        cdir = os.path.join(tmp, "bad_combos")
        os.makedirs(cdir)
        with open(os.path.join(cdir, "broken.yaml"), "w", encoding="utf-8") as f:
            f.write("combo_id: [unclosed\n  - op: parallel\n")
        p = _run_py(tmp, db, adb, extra=["--combo-dir", cdir])
        assert p.returncode == 2, (p.returncode, p.stderr)  # 非 QuantError → 通用 exit 2
        st = AnalyticsStore(adb)
        try:
            n_phase = st._conn.execute("SELECT COUNT(*) FROM sig_phase WHERE run_id LIKE ?", (RUN_DATE + "-%",)).fetchone()[0]
            n_open = st._conn.execute("SELECT COUNT(*) FROM run_seq WHERE state='open'").fetchone()[0]
            assert n_phase == 0 and n_open == 0, (n_phase, n_open)
        finally:
            st.close()


def test_trend_param_guards():
    """门禁提示：trend 与 dip 同口径 init 守卫。"""
    from modules.trend.impl import Module
    cfg = load_module_yaml(os.path.join(ROOT, "modules", "trend", "module.yaml"))
    for key, bad in (("breakout_n", 0), ("vol_ratio_min", -0.1), ("max_pct_from_ma20", 0),
                     ("ma", []), ("ma", [20, 5]), ("ma", [5, 5]), ("ma", [0, 5])):
        c = copy.deepcopy(cfg)
        c.params[key] = bad
        try:
            Module(c)
            assert False, f"{key}={bad!r} 应 DataError invalid_param"
        except DataError as e:
            assert "invalid_param" in str(e)


def test_limit_rules_impossible_date_rejected():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "limit_rules.yaml")
        for d in ('"2026-02-30"', '"2026-13-45"', '"2026-00-10"'):  # 加引号 → yaml 当字符串放行，靠 fromisoformat 拦
            with open(path, "w", encoding="utf-8") as f:
                f.write(f"version: t\nrules:\n  - board: main\n    effective_from: {d}\n    limit_pct: 0.10\n")
            try:
                load_limit_rules(path)
                assert False, f"{d} 应 EnvError"
            except EnvError as e:
                assert "合法日期" in str(e), str(e)
        # 不加引号的 2026-02-30 由 yaml 解析期即拒绝（解析失败 → EnvError），同样 fail-closed
        with open(path, "w", encoding="utf-8") as f:
            f.write("version: t\nrules:\n  - board: main\n    effective_from: 2026-02-30\n    limit_pct: 0.10\n")
        try:
            load_limit_rules(path)
            assert False
        except EnvError:
            pass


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
