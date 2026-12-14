"""core 基础层 + analytics DDL 验收测试（详设 v3.1 §3 / §8）。

可 `python3 -m pytest tests/test_core.py` 或 `python3 tests/test_core.py` 直接跑。
"""

import os
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import (
    AnalyticsStore,
    DataError,
    EnvError,
    ExitCode,
    QuantError,
    Signal,
    SqliteMarketReader,
    compute_run_params_hash,
    load_module_yaml,
    validate_signal,
)

TABLES = [
    "sig_run", "sig", "sig_phase", "module_run", "sig_combo",
    "universe_audit", "universe_pool", "audit_log", "schema_history",
]

INDEXES = [
    "idx_sig_run_data_as_of", "idx_sig_code_date", "idx_sig_run_id",
    "idx_universe_audit_rules",
]


def _make_signal(**overrides):
    base = dict(
        market="sh", code="600000", date="2026-12-10", direction="long",
        score=0.8, confidence=0.7, reason="test", module_id="trend",
        params_hash="abc123", ttl_days=3, tags=["a"],
    )
    base.update(overrides)
    return Signal(**base)


def _make_daily_db(tmp):
    """建一个含 daily_kline 的最小 market.db，返回路径。"""
    db = os.path.join(tmp, "market.db")
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE daily_kline (market TEXT, code TEXT, date TEXT, open REAL, "
        "high REAL, low REAL, close REAL, volume REAL, amount_cents INTEGER)"
    )
    conn.executemany(
        "INSERT INTO daily_kline VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("sh", "600000", "2026-12-09", 1.0, 2.0, 0.5, 1.5, 100.0, 10000),
            ("sh", "600000", "2026-12-10", 1.1, 2.1, 0.6, 1.6, 110.0, 11000),
            ("sh", "600000", "2026-12-11", 1.2, 2.2, 0.7, 1.7, 120.0, 12000),
        ],
    )
    conn.commit()
    conn.close()
    return db


def _write_module_yaml(tmp, overrides=None):
    import yaml
    base = {
        "id": "trend", "name": "趋势突破", "category": "technical", "version": "1.0.0",
        "entry": "run", "inputs": ["daily_kline", "meta_symbol"], "outputs": ["Signal"],
        "warmup_days": 124, "cost_ms_budget": 800,
        "params_schema": {"ma": {"type": "array", "items": "int", "default": [5, 10, 20]}},
        "score_calibration": "pct_rank", "degradable": False,
        "min_freq": "1d", "on_below_min": "disable",
    }
    base.update(overrides or {})
    path = os.path.join(tmp, "module.yaml")
    with open(path, "w", encoding="utf-8") as f:
        yaml.safe_dump(base, f, allow_unicode=True, sort_keys=False)
    return path


def test_signal_valid():
    assert validate_signal(_make_signal()) == []


def test_signal_invalid_direction():
    s = _make_signal(direction="hack")
    errs = validate_signal(s)
    assert errs, "invalid direction must be rejected"
    assert any("direction" in e for e in errs)


def test_signal_invalid_score_range():
    for score in (-0.1, 1.1):
        assert validate_signal(_make_signal(score=score)), f"score={score} must fail"
    for confidence in (-0.01, 1.01):
        assert validate_signal(_make_signal(confidence=confidence)), f"confidence={confidence} must fail"


def test_signal_code_market_mismatch():
    s = _make_signal(code="000001")  # sz 前缀放到 sh 市场下
    errs = validate_signal(s)
    assert any("code_market_mismatch" in e for e in errs)


def test_signal_empty_params_hash():
    assert validate_signal(_make_signal(params_hash=""))


def test_signal_invalid_ttl():
    assert validate_signal(_make_signal(ttl_days=0))


def test_signal_invalid_as_of():
    assert validate_signal(_make_signal(as_of="not-a-date"))


def test_signal_invalid_date():
    # 空 / 非法 date 必须拒收（date 落库 sig.date NOT NULL）
    assert validate_signal(_make_signal(date=""))
    errs = validate_signal(_make_signal(date="not-a-date"))
    assert any("date" in e for e in errs)


def test_exit_codes():
    assert ExitCode.OK == 0
    assert ExitCode.DATA == 1
    assert ExitCode.ENV == 2
    assert isinstance(DataError("x"), QuantError)
    assert DataError("x").code == ExitCode.DATA
    assert EnvError("y").code == ExitCode.ENV


def test_analytics_store_idempotent():
    with tempfile.TemporaryDirectory() as tmp:
        db = os.path.join(tmp, "analytics.db")
        st = AnalyticsStore(db)
        try:
            st.apply_migrations()  # 第二遍
            st.apply_migrations()  # 第三遍
            names = {r["name"] for r in st.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            for t in TABLES:
                assert t in names, f"missing table {t}"
            idx = {r["name"] for r in st.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'")}
            for i in INDEXES:
                assert i in idx, f"missing index {i}"
        finally:
            st.close()

        # 重新打开，仍幂等，schema_history.seq 单调递增
        st2 = AnalyticsStore(db)
        try:
            seqs = [r["seq"] for r in st2.conn.execute(
                "SELECT seq FROM schema_history ORDER BY seq")]
            assert seqs == sorted(seqs), "seq 必须单调递增"
            assert len(seqs) >= 1
        finally:
            st2.close()


def test_readonly_connection():
    with tempfile.TemporaryDirectory() as tmp:
        db = os.path.join(tmp, "market.db")
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE trade_calendar (date TEXT)")
        conn.commit()
        conn.close()

        reader = SqliteMarketReader(db)
        try:
            assert reader.query_only() is True
            assert reader.conn.execute("PRAGMA query_only").fetchone()[0] == 1
            try:
                reader.conn.execute("INSERT INTO trade_calendar VALUES ('2026-12-10')")
                reader.conn.commit()
                cnt = reader.conn.execute("SELECT COUNT(*) FROM trade_calendar").fetchone()[0]
                assert cnt == 0, "query_only 未拦截写入"
            except sqlite3.OperationalError:
                pass  # 被拦截即符合预期
        finally:
            reader.close()


def test_run_params_hash_deterministic():
    modules = {"trend": "h1", "dip": "h2"}
    h1 = compute_run_params_hash(modules, "ch", "2026-12-10", "lh", "v1")
    h2 = compute_run_params_hash(modules, "ch", "2026-12-10", "lh", "v1")
    assert h1 == h2
    # 模块顺序不影响（按 module_id 升序）
    h3 = compute_run_params_hash({"dip": "h2", "trend": "h1"}, "ch", "2026-12-10", "lh", "v1")
    assert h1 == h3


def test_reader_missing_db_env_error():
    # 缺 market.db → EnvError(2)，而非裸 sqlite3.OperationalError
    with tempfile.TemporaryDirectory() as tmp:
        missing = os.path.join(tmp, "nope.db")
        try:
            SqliteMarketReader(missing)
            assert False, "缺失 market.db 应抛 EnvError(2)"
        except EnvError as e:
            assert e.code == ExitCode.ENV


def test_cross_section_as_of_pit():
    # date 晚于 as_of 时不得泄露未来行
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_daily_db(tmp)
        reader = SqliteMarketReader(db)
        try:
            rows = reader.cross_section("2026-12-10", ["market", "code", "date"], as_of="2026-12-11")
            assert len(rows) == 1 and rows[0]["date"] == "2026-12-10"
            future = reader.cross_section("2026-12-11", ["market", "code", "date"], as_of="2026-12-10")
            assert future == [], "date > as_of 必须被截断为空"
        finally:
            reader.close()


def test_cross_section_reject_freq():
    # 非 daily 频率必须报 DataError，不能静默返回日线
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_daily_db(tmp)
        reader = SqliteMarketReader(db)
        try:
            for fn, args in (
                (reader.cross_section, ("2026-12-10", ["market", "code"])),
                (reader.bars, ("sh", "600000", "2026-12-09", "2026-12-11")),
            ):
                try:
                    fn(*args, freq="1h")
                    assert False, f"{fn.__name__} freq=1h 应报错"
                except DataError as e:
                    assert e.code == ExitCode.DATA
        finally:
            reader.close()


def test_cross_section_unknown_field():
    # 请求不支持的字段必须报 DataError，不能静默丢弃
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_daily_db(tmp)
        reader = SqliteMarketReader(db)
        try:
            try:
                reader.cross_section("2026-12-10", ["pct_chg"])
                assert False, "不支持的字段应报错"
            except DataError as e:
                assert "pct_chg" in str(e)
        finally:
            reader.close()


def test_write_signals_executemany():
    with tempfile.TemporaryDirectory() as tmp:
        st = AnalyticsStore(os.path.join(tmp, "analytics.db"))
        try:
            sigs = [
                _make_signal(code="600000", module_id="m1", params_hash="p1"),
                _make_signal(code="600001", module_id="m2", params_hash="p2"),
            ]
            st.write_signals("r1", sigs)
            n = st.conn.execute("SELECT COUNT(*) FROM sig WHERE run_id='r1'").fetchone()[0]
            assert n == 2
        finally:
            st.close()


def test_write_universe_pool_executemany():
    with tempfile.TemporaryDirectory() as tmp:
        st = AnalyticsStore(os.path.join(tmp, "analytics.db"))
        try:
            st.write_universe_pool("r1", [("sh", "600000"), ("sz", "000001")])
            m = st.conn.execute("SELECT COUNT(*) FROM universe_pool WHERE run_id='r1'").fetchone()[0]
            assert m == 2
        finally:
            st.close()


def test_analytics_store_unwritable_db_env_error():
    # analytics.db 不可打开（目录不存在）→ EnvError(2)，而非裸 traceback
    with tempfile.TemporaryDirectory() as tmp:
        bad = os.path.join(tmp, "no_such_dir", "analytics.db")
        try:
            AnalyticsStore(bad)
            assert False, "不可打开的 db 应抛 EnvError(2)"
        except EnvError as e:
            assert e.code == ExitCode.ENV


def test_analytics_store_missing_migrations_env_error():
    # migrations 目录缺失/不可读 → EnvError(2)
    import core.analytics as analytics
    with tempfile.TemporaryDirectory() as tmp:
        db = os.path.join(tmp, "analytics.db")
        old = analytics._MIGRATIONS_DIR
        analytics._MIGRATIONS_DIR = os.path.join(tmp, "no_migrations")
        try:
            try:
                AnalyticsStore(db)
                assert False, "migrations 目录缺失应抛 EnvError(2)"
            except EnvError as e:
                assert e.code == ExitCode.ENV
        finally:
            analytics._MIGRATIONS_DIR = old


def test_migration_applied_missing_table_and_reraises():
    # 仅缺表才返回 False；其它 OperationalError 必须重新抛出，不掩蔽真实失败
    with tempfile.TemporaryDirectory() as tmp:
        st = AnalyticsStore(os.path.join(tmp, "analytics.db"))
        try:
            st.conn.execute("DROP TABLE schema_history")
            st.conn.commit()
            assert st._migration_applied("whatever") is False

            st.conn.execute("CREATE TABLE schema_history (seq INTEGER PRIMARY KEY, broken TEXT, ts TEXT)")
            st.conn.commit()
            try:
                st._migration_applied("x")
                assert False, "非缺表错误应重新抛出"
            except sqlite3.OperationalError:
                pass
        finally:
            st.close()


def test_load_module_yaml_ok():
    with tempfile.TemporaryDirectory() as tmp:
        cfg = load_module_yaml(_write_module_yaml(tmp))
        assert cfg.id == "trend"
        assert cfg.warmup_days == 124
        assert cfg.degradable is False
        assert cfg.inputs == ["daily_kline", "meta_symbol"]


def test_load_module_yaml_type_errors():
    # degradable: "false"（字符串）→ 不得 bool() 成 True，须 EnvError(2)
    with tempfile.TemporaryDirectory() as tmp:
        p = _write_module_yaml(tmp, {"degradable": "false"})
        try:
            load_module_yaml(p)
            assert False, "degradable 字符串应报 EnvError"
        except EnvError as e:
            assert e.code == ExitCode.ENV
    # warmup_days 非数字 → EnvError(2)
    with tempfile.TemporaryDirectory() as tmp:
        p = _write_module_yaml(tmp, {"warmup_days": "abc"})
        try:
            load_module_yaml(p)
            assert False, "warmup_days 非数字应报 EnvError"
        except EnvError as e:
            assert e.code == ExitCode.ENV
    # inputs 为字符串（非数组）→ EnvError(2)，不得 list() 拆成单字符
    with tempfile.TemporaryDirectory() as tmp:
        p = _write_module_yaml(tmp, {"inputs": "daily_kline"})
        try:
            load_module_yaml(p)
            assert False, "inputs 字符串应报 EnvError"
        except EnvError as e:
            assert e.code == ExitCode.ENV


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
