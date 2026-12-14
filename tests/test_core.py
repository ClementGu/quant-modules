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
