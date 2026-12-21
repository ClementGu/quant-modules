"""core 基础层 + analytics DDL 验收测试（详设 v3.1 §3 / §8）。

可 `python3 -m pytest tests/test_core.py` 或 `python3 tests/test_core.py` 直接跑。
"""

import hashlib
import json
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
    canonical_json,
    compute_run_params_hash,
    load_module_yaml,
    module_params_hash,
    validate_signal,
)
from core.errors import _wrap_sqlite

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
                pass   # 直接调用时 re-raise 原异常；经 apply_migrations 的 @_wrap_sqlite 才映射为 QuantError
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


# ===================== v3.2.2 增补（§3.2/§3.3/§3.4/§3.6/§8.x） =====================

def test_module_params_hash_canonical_json():
    # §3.2（C-v3.2-8）：module_params_hash = sha256(canonical_json(params))，与 run_params_hash 同一序列化器
    params = {"ma": [5, 10], "vol_ratio_min": 1.0}
    expected = hashlib.sha256(
        json.dumps(params, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    assert module_params_hash(params) == expected
    assert module_params_hash({"b": 1, "a": [1, 2]}) == module_params_hash({"a": [1, 2], "b": 1})


def test_validate_signal_non_hashable_no_typeerror():
    # §3.2 低危：非 hashable market/direction 不抛 TypeError，按校验失败处理
    from dataclasses import replace
    for bad in (replace(_make_signal(), market=["sh"]), replace(_make_signal(), direction=["long"])):
        errs = validate_signal(bad)
        assert errs, "非 hashable 输入应返回校验错误而非抛 TypeError"


def test_resolve_params_deepcopy_no_alias():
    # §3.4 低危：默认值 deepcopy，跨实例不别名泄漏
    with tempfile.TemporaryDirectory() as tmp:
        p = _write_module_yaml(tmp)
        cfg1 = load_module_yaml(p)
        cfg2 = load_module_yaml(p)
        cfg1.params["ma"].append(999)
        assert 999 not in cfg2.params["ma"]


def test_sqlite_mapping_five_types():
    # §3.6：五类 sqlite 异常统一映射（不裸抛 sqlite3.*）
    def _raise(exc):
        raise exc

    wrapped = _wrap_sqlite(_raise)

    def _case(exc, want_code, want_reason):
        try:
            wrapped(exc)
            assert False, f"{exc!r} 应被映射"
        except QuantError as e:
            assert e.code == want_code, f"{exc!r} -> code {e.code}"
            assert want_reason in str(e), f"{exc!r} -> {str(e)}"

    _case(sqlite3.OperationalError("no such table: daily_kline"), ExitCode.ENV, "schema_missing")
    _case(sqlite3.OperationalError("no such column: foo"), ExitCode.ENV, "schema_missing")
    _case(sqlite3.DatabaseError("file is not a database"), ExitCode.ENV, "db_unreadable")
    _case(sqlite3.DatabaseError("malformed database schema"), ExitCode.ENV, "db_unreadable")
    _case(sqlite3.OperationalError("database is locked"), ExitCode.ENV, "db_busy")
    _case(sqlite3.OperationalError("disk I/O error"), ExitCode.ENV, "db_busy")
    _case(sqlite3.IntegrityError("UNIQUE constraint failed: x"), ExitCode.DATA, "integrity_violation")
    _case(sqlite3.Error("some other db error"), ExitCode.DATA, "db_error")


def test_as_of_none_caps_to_data_as_of():
    # §3.3（C-v3.2-6）：as_of=None 在 bars/cross_section/trading_days/universe_attributes 四方法全部按 data_as_of 封顶
    with tempfile.TemporaryDirectory() as tmp:
        db = os.path.join(tmp, "market.db")
        conn = sqlite3.connect(db)
        conn.executescript(
            "CREATE TABLE daily_kline (market TEXT, code TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount_cents INTEGER);"
            "CREATE TABLE trade_calendar (date TEXT);"
            "CREATE TABLE meta_symbol (market TEXT, code TEXT, name TEXT, board TEXT, is_st INTEGER, list_date TEXT);"
            "CREATE TABLE symbol_registry (market TEXT, code TEXT, status TEXT, kind TEXT, first_seen TEXT, last_seen TEXT);"
        )
        conn.executemany("INSERT INTO daily_kline VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", [
            ("sh", "600000", "2026-12-09", 1, 2, 0.5, 1.5, 100, 10000),
            ("sh", "600000", "2026-12-10", 1, 2, 0.5, 1.5, 100, 10000),
        ])
        conn.executemany("INSERT INTO trade_calendar VALUES (?)", [
            ("2026-12-09",), ("2026-12-10",), ("2026-12-11",),
        ])
        conn.execute("INSERT INTO meta_symbol VALUES ('sh','600000','x','main',0,'2026-01-05')")
        conn.execute("INSERT INTO symbol_registry VALUES ('sh','600000','listed','stock','2026-01-05','2026-12-10')")
        conn.commit()
        conn.close()

        reader = SqliteMarketReader(db)
        try:
            assert reader.data_as_of == "2026-12-10"
            # trade_calendar 最大日 12-11 > data_as_of 12-10：trading_days as_of=None 必须封顶到 12-10
            assert reader.trading_days("2026-12-09", "2026-12-11", as_of=None) == ["2026-12-09", "2026-12-10"]
            assert reader.trading_days("2026-12-09", "2026-12-11", as_of="2026-12-10") == ["2026-12-09", "2026-12-10"]
            assert reader.bars("sh", "600000", "2026-12-09", "2026-12-11", as_of=None) == reader.bars("sh", "600000", "2026-12-09", "2026-12-11", as_of="2026-12-10")
            assert reader.cross_section("2026-12-10", ["market", "code", "date"], as_of=None) == reader.cross_section("2026-12-10", ["market", "code", "date"], as_of="2026-12-10")
            a_none = reader.universe_attributes(as_of=None)
            a_das = reader.universe_attributes(as_of="2026-12-10")
            assert a_none == a_das
            assert a_none[0].as_of == "2026-12-10"
        finally:
            reader.close()


def test_daily_dates_cte_matches_distinct_sql():
    """C8：daily_dates 的递归 CTE 实现必须与旧 SELECT DISTINCT 逐项等价（含 as_of 封顶/空区间/跨多票）。"""
    with tempfile.TemporaryDirectory() as tmp:
        db = os.path.join(tmp, "market.db")
        conn = sqlite3.connect(db)
        conn.executescript(
            "CREATE TABLE daily_kline (market TEXT, code TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount_cents INTEGER);"
            "CREATE INDEX idx_kline_date ON daily_kline (date);"
        )
        rows = []
        for code in ("600000", "600001"):
            for d in ("2026-12-08", "2026-12-09", "2026-12-10", "2026-12-14"):
                rows.append(("sh", code, d, 1, 2, 0.5, 1.5, 100, 10000))
        conn.executemany("INSERT INTO daily_kline VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        conn.commit()
        conn.close()

        reader = SqliteMarketReader(db)
        try:
            def old(start, end, as_of):
                cap = reader._cap(as_of)
                return [r[0] for r in reader.conn.execute(
                    "SELECT DISTINCT date FROM daily_kline WHERE date>=? AND date<=? AND date<=? ORDER BY date",
                    (start, end, cap)).fetchall()]

            cases = [
                ("0001-01-01", "2026-12-31", None),
                ("2026-12-09", "2026-12-14", None),
                ("2026-12-09", "2026-12-14", "2026-12-10"),
                ("2026-12-10", "2026-12-10", "2026-12-10"),
                ("2026-12-15", "2026-12-20", None),
                ("2026-12-20", "2026-12-15", None),
            ]
            for start, end, as_of in cases:
                got = reader.daily_dates(start, end, as_of=as_of)
                assert got == old(start, end, as_of), (start, end, as_of, got)
            assert reader.daily_dates("2026-12-09", "2026-12-14", as_of=None) == [
                "2026-12-09", "2026-12-10", "2026-12-14"]
            assert reader.daily_dates("2026-12-09", "2026-12-14", as_of="2026-12-10") == ["2026-12-09", "2026-12-10"]
            assert reader.daily_dates("2026-12-20", "2026-12-15") == []
        finally:
            reader.close()


def test_run_params_hash_exact_formula():
    # §8.x-7 / §3.5 O1：run_params_hash 与 sha256(canonical_json(...)) 算式一致
    h = compute_run_params_hash({"trend": "h1"}, "ch", "2026-12-10", "lh", "v1")
    payload = {
        "modules": {"trend": "h1"},
        "combo_hash": "ch",
        "data_as_of": "2026-12-10",
        "limit_rules_hash": "lh",
        "code_version": "v1",
    }
    assert h == hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def test_field_contract_consistency():
    # §8.x-2：field_contract 的 sig 字段与 Signal dataclass / DDL 三者一致；weak 列已无
    import yaml
    import core.analytics as analytics

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "contracts", "analytics", "field_contract.yaml"), encoding="utf-8") as f:
        contract = yaml.safe_load(f)

    fields = set(contract["tables"]["sig"]["fields"])
    signal_fields = set(Signal.__dataclass_fields__)
    expected = (signal_fields - {"tags", "trace"}) | {"tags_json", "trace_json", "run_id"}
    assert fields == expected, f"field_contract 与 Signal 不一致: {fields ^ expected}"
    assert "weak" not in fields

    with open(os.path.join(analytics._MIGRATIONS_DIR, "0001_analytics.sql"), encoding="utf-8") as f:
        m1 = f.read()
    conn = sqlite3.connect(":memory:")
    conn.executescript(m1)
    ddl_cols = {row[1] for row in conn.execute("PRAGMA table_info(sig)")}
    conn.close()
    assert ddl_cols == fields, f"DDL 与 field_contract 不一致: {ddl_cols ^ fields}"


def test_universe_pool_traceable_by_run_id():
    # §8.x-4：universe_pool 能按 run_id 追溯该 run 具体 pool 明细
    with tempfile.TemporaryDirectory() as tmp:
        st = AnalyticsStore(os.path.join(tmp, "analytics.db"))
        try:
            st.write_universe_pool("r1", [("sh", "600000"), ("sz", "000001")])
            st.write_universe_pool("r2", [("sh", "600000")])
            got = [tuple(r) for r in st.conn.execute(
                "SELECT market, code FROM universe_pool WHERE run_id='r1' ORDER BY market, code")]
            assert got == [("sh", "600000"), ("sz", "000001")]
        finally:
            st.close()


def test_sig_combo_direction_check():
    # §8.x-6：sig_combo 写入非法 direction 被 CHECK 拒绝（→ DataError integrity_violation）
    with tempfile.TemporaryDirectory() as tmp:
        st = AnalyticsStore(os.path.join(tmp, "analytics.db"))
        try:
            try:
                st.write_combo("r1", "c1", "sh", "600000", "2026-12-10", "hold", 0.5, 0.5, "[]")
                assert False, "非法 direction 应被 CHECK 拒绝"
            except DataError as e:
                assert "integrity_violation" in str(e)
            assert st.conn.execute("SELECT COUNT(*) FROM sig_combo").fetchone()[0] == 0
        finally:
            st.close()


def test_write_run_degraded_json_validation():
    # §8.x-7（C-v3.2-10）：write_run 写侧强校验；'NOT-JSON'/'{}'/'[1,2]' → DataError，0 行落地
    with tempfile.TemporaryDirectory() as tmp:
        st = AnalyticsStore(os.path.join(tmp, "analytics.db"))
        try:
            for bad in ("NOT-JSON", "{}", "[1,2]"):
                try:
                    st.write_run("r_bad", "v1", "ph", "ch", "uh", "lh", "2026-12-10", "2026-12-10", "cf", "ok", bad, "s", "f")
                    assert False, f"degraded_reasons_json={bad!r} 应被拒"
                except DataError as e:
                    assert "degraded_json_invalid" in str(e)
            assert st.conn.execute("SELECT COUNT(*) FROM sig_run").fetchone()[0] == 0
            st.write_run("r_ok", "v1", "ph", "ch", "uh", "lh", "2026-12-10", "2026-12-10", "cf", "ok", "[]", "s", "f")
            st.write_run("r_ok2", "v1", "ph", "ch", "uh", "lh", "2026-12-10", "2026-12-10", "cf", "degraded", '["calendar_missing"]', "s", "f")
            assert st.conn.execute("SELECT COUNT(*) FROM sig_run").fetchone()[0] == 2
        finally:
            st.close()


def test_audit_log_same_timestamp_no_collision():
    # §8.x-8（C-v3.2-1）：固定时钟 + 同 ts/actor/action 两次 write_audit 都成功且 id 递增
    with tempfile.TemporaryDirectory() as tmp:
        st = AnalyticsStore(os.path.join(tmp, "analytics.db"), clock=lambda: "2026-12-10T00:00:00+00:00")
        try:
            id1 = st.write_audit("alice", "act", "target", '{"k":"v"}')
            id2 = st.write_audit("alice", "act", "target", '{"k":"v"}')
            assert isinstance(id1, int) and isinstance(id2, int)
            assert id2 > id1
            assert st.conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 2
            cols = st.conn.execute("PRAGMA table_info(audit_log)").fetchall()
            assert cols[0]["name"] == "id" and cols[0]["pk"] == 1
        finally:
            st.close()


def test_migration_0002_rebuild_audit_log():
    # §8.x-9：0002 迁移前后行数守恒、首列 id pk=1、索引存在、seq 增到 2 且只增一次
    import core.analytics as analytics

    with open(os.path.join(analytics._MIGRATIONS_DIR, "0001_analytics.sql"), encoding="utf-8") as f:
        m1 = f.read()
    with open(os.path.join(analytics._MIGRATIONS_DIR, "0002_audit_log_pk.sql"), encoding="utf-8") as f:
        _m2 = f.read()

    with tempfile.TemporaryDirectory() as tmp:
        db = os.path.join(tmp, "analytics.db")
        conn = sqlite3.connect(db)
        conn.executescript(m1)  # 模拟 PR#1 已落 0001
        conn.executemany(
            "INSERT INTO audit_log (ts, actor, action, target, detail_json) VALUES (?, ?, ?, ?, ?)",
            [("t1", "a", "x", None, None), ("t2", "b", "y", "tgt", '{"k":1}'), ("t3", "a", "x", None, None)],
        )
        conn.execute(
            "INSERT INTO schema_history (schema_hash, ts) VALUES (?, ?)",
            (hashlib.sha256(m1.encode("utf-8")).hexdigest(), "2026-12-10T00:00:00+00:00"),
        )
        conn.commit()
        conn.close()

        st = AnalyticsStore(db)  # runner 只应用 0002
        try:
            assert st.conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 3
            cols = st.conn.execute("PRAGMA table_info(audit_log)").fetchall()
            assert cols[0]["name"] == "id" and cols[0]["pk"] == 1
            assert "INT" in cols[0]["type"].upper()
            idx = {r["name"] for r in st.conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            assert "idx_audit_log_ts_actor_action" in idx
            seqs = [r["seq"] for r in st.conn.execute("SELECT seq FROM schema_history ORDER BY seq")]
            assert seqs[:5] == [1, 2, 3, 4, 5] and seqs == list(range(1, len(seqs) + 1))   # 前缀台账锁定（0001~0005）；追加迁移（0006/0007/0008…）连续单调——派单§3 迁移只增
            # 迁移逐个按序套用：序号必须是 1..迁移目录下的迁移文件数，无跳号、无重复（两分支合并语义并集：双方断言同留）
            n_mig = len([f for f in os.listdir(analytics._MIGRATIONS_DIR) if f.endswith(".sql")])
            assert seqs == list(range(1, n_mig + 1)), (seqs, n_mig)
            assert seqs.count(2) == 1
            assert seqs.count(3) == 1
            assert seqs.count(4) == 1
            assert seqs.count(5) == 1
        finally:
            st.close()


def test_migration_bypass_detection():
    # §8.x-10（C-v3.2.1）：绕过 runner 直接 executescript(0002) 后经 runner → migration_state_inconsistent
    import core.analytics as analytics

    with open(os.path.join(analytics._MIGRATIONS_DIR, "0001_analytics.sql"), encoding="utf-8") as f:
        m1 = f.read()
    with open(os.path.join(analytics._MIGRATIONS_DIR, "0002_audit_log_pk.sql"), encoding="utf-8") as f:
        m2 = f.read()

    with tempfile.TemporaryDirectory() as tmp:
        db = os.path.join(tmp, "analytics.db")
        conn = sqlite3.connect(db)
        conn.executescript(m1)
        conn.executescript(m2)  # 绕过 runner，未写 schema_history
        conn.commit()
        conn.close()
        try:
            AnalyticsStore(db)
            assert False, "绕过 runner 重跑应被检测"
        except EnvError as e:
            assert e.code == ExitCode.ENV
            assert "migration_state_inconsistent" in str(e)



def test_data_as_of_unavailable_empty_daily_kline():
    # 缺陷1：daily_kline 空 → data_as_of 抛 EnvError(2) data_as_of_unavailable（非 None/TypeError）
    with tempfile.TemporaryDirectory() as tmp:
        db = os.path.join(tmp, "market.db")
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE daily_kline (market TEXT, code TEXT, date TEXT, open REAL, "
            "high REAL, low REAL, close REAL, volume REAL, amount_cents INTEGER)"
        )
        conn.commit()
        conn.close()
        reader = SqliteMarketReader(db)
        try:
            try:
                reader.data_as_of
                assert False, "空 daily_kline 应抛 EnvError(2)"
            except EnvError as e:
                assert e.code == ExitCode.ENV
                assert "data_as_of_unavailable" in str(e)
        finally:
            reader.close()



def test_write_run_bundle_atomic():
    # §6.1 步骤 5：单事务；任一写失败（非法 combo direction → CHECK 拒）整批回滚，六表 0 行
    with tempfile.TemporaryDirectory() as tmp:
        st = AnalyticsStore(os.path.join(tmp, "analytics.db"))
        try:
            combo_rows = [("c1", "sh", "600000", "2026-12-10", "hold", 0.5, 0.5, "[]")]
            try:
                st.write_run_bundle(
                    "r1", "v1", "ph", "ch", "uh", "lh", "2026-12-10", "2026-12-10", "cf",
                    "ok", "[]", "s", "f", [], [], combo_rows, "pool_hash", 1, "{}", [("sh", "600000")],
                )
                assert False, "非法 direction 应 DataError"
            except DataError as e:
                assert "integrity_violation" in str(e)
            for t in ("sig_run", "sig", "module_run", "sig_combo", "universe_audit", "universe_pool"):
                n = st.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                assert n == 0, f"{t} 应 0 行"
        finally:
            st.close()


def test_write_run_bundle_success():
    with tempfile.TemporaryDirectory() as tmp:
        st = AnalyticsStore(os.path.join(tmp, "analytics.db"))
        try:
            sigs = [_make_signal(code="600000", module_id="trend", params_hash="p1")]
            module_runs = [("trend", "ok", 10, "1d", "1d", 0)]
            combo_rows = [("c1", "sh", "600000", "2026-12-10", "long", 0.5, 0.5, "[]")]
            st.write_run_bundle(
                "r1", "v1", "ph", "ch", "uh", "lh", "2026-12-10", "2026-12-10", "cf",
                "ok", "[]", "s", "f", sigs, module_runs, combo_rows, "pool_hash", 1, "{}",
                [("sh", "600000")],
            )
            for t, want in (("sig_run", 1), ("sig", 1), ("module_run", 1), ("sig_combo", 1),
                            ("universe_audit", 1), ("universe_pool", 1)):
                assert st.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == want, t
        finally:
            st.close()


def test_migration_0003_upgrade():
    # 模拟 0001+0002 已落库且有旧 sig_run 行 → 开 AnalyticsStore 只跑 0003(+0004)，断言回填/索引/seq
    import core.analytics as analytics
    with open(os.path.join(analytics._MIGRATIONS_DIR, "0001_analytics.sql"), encoding="utf-8") as f:
        m1 = f.read()
    with open(os.path.join(analytics._MIGRATIONS_DIR, "0002_audit_log_pk.sql"), encoding="utf-8") as f:
        m2 = f.read()
    with tempfile.TemporaryDirectory() as tmp:
        db = os.path.join(tmp, "analytics.db")
        conn = sqlite3.connect(db)
        conn.executescript(m1)
        conn.executescript(m2)
        conn.execute(
            "INSERT INTO sig_run (run_id, code_version, run_params_hash, combo_hash, universe_hash, "
            "limit_rules_hash, data_as_of, config_hash, status, degraded_reasons_json, started_at, finished_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("2026-12-09-0001", "v1", "ph", "ch", "uh", "lh", "2026-12-09", "cf", "ok", "[]", "s", "f"),
        )
        conn.execute("INSERT INTO schema_history (schema_hash, ts) VALUES (?, ?)", (hashlib.sha256(m1.encode()).hexdigest(), "t1"))
        conn.execute("INSERT INTO schema_history (schema_hash, ts) VALUES (?, ?)", (hashlib.sha256(m2.encode()).hexdigest(), "t2"))
        conn.commit()
        conn.close()
        st = AnalyticsStore(db)
        try:
            row = st.conn.execute("SELECT run_id, as_of FROM sig_run WHERE run_id='2026-12-09-0001'").fetchone()
            assert row["run_id"] == "2026-12-09-0001"   # 旧 run_id 不回改
            assert row["as_of"] == "2026-12-09"         # as_of 回填 = data_as_of
            idx = {r["name"] for r in st.conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            assert "idx_sig_run_as_of" in idx
            seqs = [r["seq"] for r in st.conn.execute("SELECT seq FROM schema_history ORDER BY seq")]
            assert seqs[:5] == [1, 2, 3, 4, 5] and seqs == list(range(1, len(seqs) + 1))  # 同上：前缀锁定 + 允许追加迁移
            n_mig = len([f for f in os.listdir(analytics._MIGRATIONS_DIR) if f.endswith(".sql")])
            assert seqs == list(range(1, n_mig + 1)), (seqs, n_mig)   # 覆盖全部迁移文件（合并保留双方断言）
            assert seqs.count(3) == 1 and seqs.count(4) == 1 and seqs.count(5) == 1
        finally:
            st.close()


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
