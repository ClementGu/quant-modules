"""selector 声明式筛选层验收测试（详设 v3.2.2 §4.6 / §8.x-3）。

可 `python3 tests/test_selector.py` 直接跑。
"""

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import AnalyticsStore, DataError, EnvError, ExitCode, SqliteMarketReader
from core.context import ATTR_SCHEMA_VERSION, Ctx
from selector.config import SelectorConfig, load_config
from selector.engine import apply_selector

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUN_DAY = "2026-12-10"   # = data_as_of
HIST_DAY = "2026-12-01"  # 历史 as_of


def _weekdays(start, end):
    d = date.fromisoformat(start)
    e = date.fromisoformat(end)
    out = []
    while d <= e:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _make_market_db(tmp):
    """富 fixture：覆盖 kind/board/st/listed/listed_missing/no_bar/zero_volume/status 反例。"""
    db = os.path.join(tmp, "market.db")
    conn = sqlite3.connect(db)
    conn.executescript(
        "CREATE TABLE meta_symbol (market TEXT, code TEXT, name TEXT, board TEXT, is_st INTEGER, list_date TEXT);"
        "CREATE TABLE symbol_registry (market TEXT, code TEXT, status TEXT, kind TEXT, first_seen TEXT, last_seen TEXT);"
        "CREATE TABLE daily_kline (market TEXT, code TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount_cents INTEGER);"
        "CREATE TABLE trade_calendar (date TEXT);"
    )
    for d in _weekdays("2026-01-05", "2026-12-10"):
        conn.execute("INSERT INTO trade_calendar VALUES (?)", (d,))

    metas = [
        ("sh", "600000", "浦发", "main", 0, "2026-01-05"),   # pass
        ("sz", "300001", "创", "gem", 0, "2026-01-05"),      # pass
        ("sh", "688001", "科", "star", 0, "2026-01-05"),     # filtered_board（默认不含 star）
        ("sz", "150001", "基", "gem", 0, "2026-01-05"),      # filtered_kind（kind=fund）
        ("sh", "600001", "ST", "main", 1, "2026-01-05"),     # filtered_st
        ("sh", "600002", "新", "main", 0, "2026-12-08"),     # filtered_listed（<60 交易日）
        ("sh", "600003", "无日", "main", 0, None),           # filtered_listed_missing
        ("sz", "302132", "停", "gem", 0, "2026-01-05"),      # filtered_no_bar（status=suspended 且运行日无 bar）
        ("sh", "600004", "零量", "main", 0, "2026-01-05"),   # observed_zero_volume（运行日 volume=0，保留）
        ("sz", "000001", "停但", "main", 0, "2026-01-05"),   # status=suspended 但运行日有 bar → 不剔除
    ]
    regs = {
        ("sh", "600000"): ("listed", "stock", "2026-01-05", "2026-12-10"),
        ("sz", "300001"): ("listed", "stock", "2026-01-05", "2026-12-10"),
        ("sh", "688001"): ("listed", "stock", "2026-01-05", "2026-12-10"),
        ("sz", "150001"): ("listed", "fund", "2026-01-05", "2026-12-10"),
        ("sh", "600001"): ("listed", "stock", "2026-01-05", "2026-12-10"),
        ("sh", "600002"): ("listed", "stock", "2026-12-08", "2026-12-10"),
        ("sh", "600003"): ("listed", "stock", None, None),
        ("sz", "302132"): ("suspended", "stock", "2026-01-05", "2026-10-12"),
        ("sh", "600004"): ("listed", "stock", "2026-01-05", "2026-12-10"),
        ("sz", "000001"): ("suspended", "stock", "2026-01-05", "2026-12-10"),
    }
    for m, c, name, board, st, ld in metas:
        conn.execute("INSERT INTO meta_symbol VALUES (?,?,?,?,?,?)", (m, c, name, board, st, ld))
    for (m, c), (status, kind, fs, ls) in regs.items():
        conn.execute("INSERT INTO symbol_registry VALUES (?,?,?,?,?,?)", (m, c, status, kind, fs, ls))

    # daily_kline：非停牌代码在 HIST_DAY 与 RUN_DAY 都有 bar；sz.302132 无 bar；sh.600004 volume=0
    for m, c, name, board, st, ld in metas:
        if (m, c) == ("sz", "302132"):
            continue
        for d in (HIST_DAY, RUN_DAY):
            vol = 0.0 if (m, c) == ("sh", "600004") else 100.0
            conn.execute(
                "INSERT INTO daily_kline VALUES (?,?,?,?,?,?,?,?,?)",
                (m, c, d, 1.0, 2.0, 0.5, 1.5, vol, 10000),
            )
    conn.commit()
    conn.close()
    return db


def _make_ctx(market, as_of=None):
    return Ctx(date=as_of or "", as_of=as_of, freq="1d", clock="", market=market,
               universe=[], params={}, logger=None, cache=None)


def _make_cfg(**overrides):
    base = dict(name="t", version=1, boards=["main", "gem"], exclude_st=True,
                listed_days_min=60, exclude_suspended=True, kinds=["stock"], min_amount_cents=None)
    base.update(overrides)
    return SelectorConfig(**base)


def test_default_filter_counts():
    # §4.6-1 前提 + §4.6-4：默认配置下 counts 与 pool 逐项正确（停牌 sz.302132 落 filtered_no_bar）
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_market_db(tmp)
        reader = SqliteMarketReader(db)
        try:
            result = apply_selector(_make_ctx(reader), _make_cfg())
            assert result.pool == [("sh", "600000"), ("sh", "600004"), ("sz", "000001"), ("sz", "300001")]
            assert result.counts == {
                "total": 10, "passed": 4,
                "filtered_kind": 1, "filtered_board": 1, "filtered_st": 1,
                "filtered_listed": 1, "filtered_listed_missing": 1, "filtered_no_bar": 1,
                "observed_zero_volume": 1,
            }
            assert ("sz", "302132") not in result.pool
        finally:
            reader.close()


def test_selector_determinism():
    # §4.6-1：同一 data_as_of 两次运行 rules_hash/pool_hash 相同、pool 逐项相同
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_market_db(tmp)
        reader = SqliteMarketReader(db)
        try:
            r1 = apply_selector(_make_ctx(reader), _make_cfg())
            r2 = apply_selector(_make_ctx(reader), _make_cfg())
            assert r1.rules_hash == r2.rules_hash
            assert r1.pool_hash == r2.pool_hash
            assert r1.pool == r2.pool
        finally:
            reader.close()


def test_boards_config_driven():
    # §4.6-2：boards [main,gem] → [main,gem,star] 只改配置、engine 零改动（engine 源码零 board 字面量）
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_market_db(tmp)
        reader = SqliteMarketReader(db)
        try:
            r1 = apply_selector(_make_ctx(reader), _make_cfg(boards=["main", "gem"]))
            assert ("sh", "688001") not in r1.pool
            r2 = apply_selector(_make_ctx(reader), _make_cfg(boards=["main", "gem", "star"]))
            assert ("sh", "688001") in r2.pool
        finally:
            reader.close()

    with open(os.path.join(ROOT, "selector", "engine.py"), encoding="utf-8") as f:
        src = f.read()
    for b in ("main", "gem", "star", "bse"):
        assert f'"{b}"' not in src and f"'{b}'" not in src, f"engine 不应硬编码 board {b!r}"


def test_boards_empty_exit0_all_filtered_board():
    # §4.6-3：boards=[] → 空 pool + exit 0（不抛异常）+ counts 全 filtered_board
    with tempfile.TemporaryDirectory() as tmp:
        db = os.path.join(tmp, "market.db")
        conn = sqlite3.connect(db)
        conn.executescript(
            "CREATE TABLE meta_symbol (market TEXT, code TEXT, name TEXT, board TEXT, is_st INTEGER, list_date TEXT);"
            "CREATE TABLE symbol_registry (market TEXT, code TEXT, status TEXT, kind TEXT, first_seen TEXT, last_seen TEXT);"
            "CREATE TABLE daily_kline (market TEXT, code TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount_cents INTEGER);"
            "CREATE TABLE trade_calendar (date TEXT);"
        )
        conn.execute("INSERT INTO trade_calendar VALUES (?)", (RUN_DAY,))
        for code in ("600000", "600001"):
            conn.execute("INSERT INTO meta_symbol VALUES (?,?,?,?,?,?)", ("sh", code, "x", "main", 0, "2026-01-05"))
            conn.execute("INSERT INTO symbol_registry VALUES (?,?,?,?,?,?)", ("sh", code, "listed", "stock", "2026-01-05", RUN_DAY))
            conn.execute("INSERT INTO daily_kline VALUES (?,?,?,?,?,?,?,?,?)", ("sh", code, RUN_DAY, 1, 2, 0.5, 1.5, 100, 10000))
        conn.commit()
        conn.close()

        reader = SqliteMarketReader(db)
        try:
            result = apply_selector(_make_ctx(reader), _make_cfg(boards=[]))
            assert result.pool == []
            assert result.counts["passed"] == 0
            assert result.counts["total"] == 2
            assert result.counts["filtered_board"] == 2
            for k in ("filtered_kind", "filtered_st", "filtered_listed", "filtered_listed_missing", "filtered_no_bar"):
                assert result.counts[k] == 0
        finally:
            reader.close()


def test_status_does_not_filter():
    # §4.6-8：status 不参与筛选——sz.000001 status=suspended 但运行日有 bar 不得剔除；
    # 反向把 status=listed 的票运行日 bar 全删 → 必须剔除并计 filtered_no_bar
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_market_db(tmp)
        reader = SqliteMarketReader(db)
        try:
            result = apply_selector(_make_ctx(reader), _make_cfg())
            assert ("sz", "000001") in result.pool  # suspended 但有 bar，不剔除
            assert ("sz", "302132") not in result.pool  # 无 bar，剔除
            assert result.counts["filtered_no_bar"] == 1
        finally:
            reader.close()

        # 反向：把一只 status='listed' 的票（sh.600000）在运行日 bar 全删 → 必须剔除
        conn = sqlite3.connect(db)
        conn.execute("DELETE FROM daily_kline WHERE market='sh' AND code='600000' AND date=?", (RUN_DAY,))
        conn.commit()
        conn.close()
        reader = SqliteMarketReader(db)
        try:
            result = apply_selector(_make_ctx(reader), _make_cfg())
            assert ("sh", "600000") not in result.pool
            assert result.counts["filtered_no_bar"] >= 2
        finally:
            reader.close()


def test_zero_volume_observed_not_filtered():
    # §4.6-9：运行日有 bar 且 volume=0 → 保留在 pool，只计 observed_zero_volume
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_market_db(tmp)
        reader = SqliteMarketReader(db)
        try:
            result = apply_selector(_make_ctx(reader), _make_cfg())
            assert ("sh", "600004") in result.pool
            assert result.counts["observed_zero_volume"] == 1
        finally:
            reader.close()


def test_universe_attributes_semantics():
    # §4.6-10：as_of 未来 → exit 2 as_of_in_future；as_of 非日期串 → exit 1；每行 as_of==data_as_of 且 pit 合法
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_market_db(tmp)
        reader = SqliteMarketReader(db)
        try:
            try:
                reader.universe_attributes(as_of="2099-01-01")
                assert False, "未来 as_of 应 exit 2"
            except EnvError as e:
                assert e.code == ExitCode.ENV
                assert "as_of_in_future" in str(e)
            try:
                reader.universe_attributes(as_of="not-a-date")
                assert False, "非法 as_of 应 exit 1"
            except DataError as e:
                assert e.code == ExitCode.DATA
            for a in reader.universe_attributes(as_of=None):
                assert a.as_of == reader.data_as_of
                assert a.pit in ("derived", "snapshot")
        finally:
            reader.close()


def test_historical_exclude_st_exit2():
    # §4.6-6：历史 as_of + exclude_st=true → exit 2 st_history_unavailable
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_market_db(tmp)
        reader = SqliteMarketReader(db)
        try:
            try:
                apply_selector(_make_ctx(reader, HIST_DAY), _make_cfg(exclude_st=True))
                assert False, "历史 as_of + exclude_st 应 exit 2"
            except EnvError as e:
                assert e.code == ExitCode.ENV
                assert "st_history_unavailable" in str(e)
        finally:
            reader.close()


def test_historical_backtest_degraded():
    # §4.6-7：历史 as_of + backtest 变体（exclude_st=false）→ 正常跑 + 两条降级；status 不参与筛选
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_market_db(tmp)
        reader = SqliteMarketReader(db)
        try:
            ctx = _make_ctx(reader, HIST_DAY)
            result = apply_selector(ctx, _make_cfg(exclude_st=False))
            assert sorted(set(ctx.degraded_reasons)) == ["st_history_unavailable", "status_history_unavailable"]
            assert ("sz", "000001") in result.pool      # suspended 但 HIST_DAY 有 bar
            assert ("sz", "302132") not in result.pool  # 无 bar
        finally:
            reader.close()


def test_rules_hash_version_and_stability():
    # §4.6-11：ATTR_SCHEMA_VERSION=="2"；同配置同 data_as_of 两次 rules_hash 相同
    assert ATTR_SCHEMA_VERSION == "2"
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_market_db(tmp)
        reader = SqliteMarketReader(db)
        try:
            h1 = apply_selector(_make_ctx(reader), _make_cfg()).rules_hash
            h2 = apply_selector(_make_ctx(reader), _make_cfg()).rules_hash
            assert h1 == h2
            # rules_hash 含 version 位：改 ATTR_SCHEMA_VERSION 语义上会变（此处只验稳定性 + 非空）
            assert len(h1) == 64
        finally:
            reader.close()


def test_universe_hash_equals_rules_hash():
    # §8.x-3：selector rules_hash 落库 universe_audit.rules_hash（同值）；sig_run.universe_hash 同源（run.py 第3单落）
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_market_db(tmp)
        reader = SqliteMarketReader(db)
        try:
            result = apply_selector(_make_ctx(reader), _make_cfg())
        finally:
            reader.close()
        st = AnalyticsStore(os.path.join(tmp, "analytics.db"))
        try:
            st.write_universe_audit("r1", result.rules_hash, result.data_as_of, result.pool_hash, len(result.pool), json.dumps(result.counts))
            got = st.conn.execute("SELECT rules_hash FROM universe_audit WHERE run_id='r1'").fetchone()[0]
            assert got == result.rules_hash
        finally:
            st.close()


def test_selector_cli_exit_codes():
    # §4.5：CLI --db --config [--as-of]；输出 5 键 JSON；db 缺 exit 2
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_market_db(tmp)
        cfg_path = os.path.join(ROOT, "selector", "universe.yaml")
        p = subprocess.run(
            [sys.executable, os.path.join(ROOT, "scripts", "selector.py"), "--db", db, "--config", cfg_path],
            capture_output=True, text=True, cwd=ROOT,
        )
        assert p.returncode == 0, p.stderr
        out = json.loads(p.stdout)
        assert set(out) == {"pool", "rules_hash", "data_as_of", "pool_hash", "counts"}

        p2 = subprocess.run(
            [sys.executable, os.path.join(ROOT, "scripts", "selector.py"), "--db", os.path.join(tmp, "nope.db"), "--config", cfg_path],
            capture_output=True, text=True, cwd=ROOT,
        )
        assert p2.returncode == 2, p2.stderr


def _write_cfg_yaml(tmp, overrides=None):
    import yaml
    base = {
        "name": "t", "version": 1, "boards": ["main", "gem"], "exclude_st": True,
        "listed_days_min": 60, "exclude_suspended": True, "kinds": ["stock"], "min_amount_cents": None,
    }
    base.update(overrides or {})
    p = os.path.join(tmp, "cfg.yaml")
    with open(p, "w", encoding="utf-8") as f:
        yaml.safe_dump(base, f, allow_unicode=True, sort_keys=False)
    return p


def test_config_min_amount_cents_unsupported():
    # 缺陷3：min_amount_cents 非 null → EnvError(2) min_amount_cents_unsupported（fail-closed，不静默）
    with tempfile.TemporaryDirectory() as tmp:
        p = _write_cfg_yaml(tmp, {"min_amount_cents": 100000000})
        try:
            load_config(p)
            assert False, "min_amount_cents 非 null 应 EnvError(2)"
        except EnvError as e:
            assert e.code == ExitCode.ENV
            assert "min_amount_cents_unsupported" in str(e)


def test_config_listed_days_min_negative_env():
    # 缺陷4：listed_days_min<0 → EnvError(2)（与 min_amount_cents 统一为配置错误）
    with tempfile.TemporaryDirectory() as tmp:
        p = _write_cfg_yaml(tmp, {"listed_days_min": -1})
        try:
            load_config(p)
            assert False, "listed_days_min<0 应 EnvError(2)"
        except EnvError as e:
            assert e.code == ExitCode.ENV
            assert "listed_days_min" in str(e)


def test_as_of_not_trading_day_exit2():
    # 缺陷2：运行日非交易日（周日 2026-12-06）→ EnvError(2) as_of_not_trading_day（非静默空池）
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_market_db(tmp)
        reader = SqliteMarketReader(db)
        try:
            try:
                apply_selector(_make_ctx(reader, "2026-12-06"), _make_cfg(exclude_st=False))
                assert False, "非交易日 as_of 应 exit 2"
            except EnvError as e:
                assert e.code == ExitCode.ENV
                assert "as_of_not_trading_day" in str(e)
        finally:
            reader.close()


def test_trade_calendar_empty_exit2():
    # 缺陷2：trade_calendar 整表空 → EnvError(2) trade_calendar_empty
    with tempfile.TemporaryDirectory() as tmp:
        db = os.path.join(tmp, "market.db")
        conn = sqlite3.connect(db)
        conn.executescript(
            "CREATE TABLE meta_symbol (market TEXT, code TEXT, name TEXT, board TEXT, is_st INTEGER, list_date TEXT);"
            "CREATE TABLE symbol_registry (market TEXT, code TEXT, status TEXT, kind TEXT, first_seen TEXT, last_seen TEXT);"
            "CREATE TABLE daily_kline (market TEXT, code TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount_cents INTEGER);"
            "CREATE TABLE trade_calendar (date TEXT);"
        )
        conn.execute("INSERT INTO meta_symbol VALUES ('sh','600000','x','main',0,'2026-01-05')")
        conn.execute("INSERT INTO symbol_registry VALUES ('sh','600000','listed','stock','2026-01-05','2026-12-10')")
        conn.execute("INSERT INTO daily_kline VALUES ('sh','600000','2026-12-10',1,2,0.5,1.5,100,10000)")
        conn.commit()
        conn.close()
        reader = SqliteMarketReader(db)
        try:
            try:
                apply_selector(_make_ctx(reader, None), _make_cfg())
                assert False, "trade_calendar 空应 exit 2"
            except EnvError as e:
                assert e.code == ExitCode.ENV
                assert "trade_calendar_empty" in str(e)
        finally:
            reader.close()


def test_selector_cli_empty_daily_kline_exit2():
    # 缺陷1：daily_kline 空 → CLI exit 2，stderr 带 data_as_of_unavailable 明文（非 TypeError）
    with tempfile.TemporaryDirectory() as tmp:
        db = os.path.join(tmp, "market.db")
        conn = sqlite3.connect(db)
        conn.executescript(
            "CREATE TABLE meta_symbol (market TEXT, code TEXT, name TEXT, board TEXT, is_st INTEGER, list_date TEXT);"
            "CREATE TABLE symbol_registry (market TEXT, code TEXT, status TEXT, kind TEXT, first_seen TEXT, last_seen TEXT);"
            "CREATE TABLE daily_kline (market TEXT, code TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount_cents INTEGER);"
            "CREATE TABLE trade_calendar (date TEXT);"
        )
        conn.execute("INSERT INTO meta_symbol VALUES ('sh','600000','x','main',0,'2026-01-05')")
        conn.execute("INSERT INTO symbol_registry VALUES ('sh','600000','listed','stock','2026-01-05','2026-12-10')")
        conn.commit()
        conn.close()
        cfg_path = os.path.join(ROOT, "selector", "universe.yaml")
        p = subprocess.run(
            [sys.executable, os.path.join(ROOT, "scripts", "selector.py"), "--db", db, "--config", cfg_path],
            capture_output=True, text=True, cwd=ROOT,
        )
        assert p.returncode == 2, p.stderr
        assert "data_as_of_unavailable" in p.stderr



def test_volume_null_not_filtered():
    # 缺陷A：运行日 bar 存在但 volume=NULL → 留池，不计 filtered_no_bar 也不计 observed_zero_volume
    with tempfile.TemporaryDirectory() as tmp:
        db = os.path.join(tmp, "market.db")
        conn = sqlite3.connect(db)
        conn.executescript(
            "CREATE TABLE meta_symbol (market TEXT, code TEXT, name TEXT, board TEXT, is_st INTEGER, list_date TEXT);"
            "CREATE TABLE symbol_registry (market TEXT, code TEXT, status TEXT, kind TEXT, first_seen TEXT, last_seen TEXT);"
            "CREATE TABLE daily_kline (market TEXT, code TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount_cents INTEGER);"
            "CREATE TABLE trade_calendar (date TEXT);"
        )
        conn.execute("INSERT INTO trade_calendar VALUES (?)", (RUN_DAY,))
        conn.execute("INSERT INTO meta_symbol VALUES ('sh','600000','x','main',0,'2026-01-05')")
        conn.execute("INSERT INTO symbol_registry VALUES ('sh','600000','listed','stock','2026-01-05',?)", (RUN_DAY,))
        conn.execute("INSERT INTO daily_kline VALUES ('sh','600000',?,1,2,0.5,1.5,NULL,10000)", (RUN_DAY,))
        conn.commit()
        conn.close()
        reader = SqliteMarketReader(db)
        try:
            result = apply_selector(_make_ctx(reader), _make_cfg(listed_days_min=0))
            assert ("sh", "600000") in result.pool
            assert result.counts["filtered_no_bar"] == 0
            assert result.counts["observed_zero_volume"] == 0
        finally:
            reader.close()


def test_config_boards_unknown_env():
    # 缺陷B：boards 含未知值 → EnvError(2)（配置值域错，与 listed_days_min<0 统一）；CLI 同 exit 2
    with tempfile.TemporaryDirectory() as tmp:
        p = _write_cfg_yaml(tmp, {"boards": ["main", "nonsense"]})
        try:
            load_config(p)
            assert False, "boards 未知值应 EnvError(2)"
        except EnvError as e:
            assert e.code == ExitCode.ENV
            assert "board" in str(e)

        db = _make_market_db(tmp)
        proc = subprocess.run(
            [sys.executable, os.path.join(ROOT, "scripts", "selector.py"), "--db", db, "--config", p],
            capture_output=True, text=True, cwd=ROOT,
        )
        assert proc.returncode == 2, proc.stderr
        assert "board" in proc.stderr or "未知" in proc.stderr



def test_M20_L8_calendar_straddle_and_cache():
    """门禁23#20：跨日历起点补 head 段；#8：apply_selector 必须消费 ctx.cache。"""
    import datetime as dt
    with tempfile.TemporaryDirectory() as tmp:
        db = os.path.join(tmp, "market.db")
        conn = sqlite3.connect(db)
        conn.executescript(
            "CREATE TABLE meta_symbol (market TEXT, code TEXT, name TEXT, board TEXT, is_st INTEGER, list_date TEXT);"
            "CREATE TABLE symbol_registry (market TEXT, code TEXT, status TEXT, kind TEXT, first_seen TEXT, last_seen TEXT);"
            "CREATE TABLE daily_kline (market TEXT, code TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount_cents INTEGER);"
            "CREATE TABLE trade_calendar (date TEXT);")
        run = dt.date.fromisoformat(RUN_DAY)
        days = [(run - dt.timedelta(days=i)).isoformat() for i in range(150)]
        conn.executemany("INSERT INTO daily_kline VALUES ('sh','600000',?,1,1,1,1,100.0,1000000)",
                         [(d,) for d in days])
        conn.execute("INSERT INTO trade_calendar VALUES (?)", (RUN_DAY,))   # 日历只覆盖运行日
        conn.execute("INSERT INTO meta_symbol VALUES ('sh','600000','x','main',0,'2008-01-02')")
        conn.execute("INSERT INTO symbol_registry VALUES ('sh','600000','listed','stock','2008-01-02',?)", (RUN_DAY,))
        conn.commit(); conn.close()
        reader = SqliteMarketReader(db)
        res = apply_selector(_make_ctx(reader), _make_cfg())
        assert ("sh", "600000") in res.pool, res.counts      # 不补 head 则 listed<60 全池尽筛
        calls = {"n": 0}
        class _C:
            def trading_days(self, *a, **k):
                calls["n"] += 1
                return reader.trading_days(*a, **k)
        ctx = Ctx(date=RUN_DAY, as_of=RUN_DAY, freq="1d", clock="", market=reader,
                  universe=[], params={}, logger=None, cache=_C())
        res2 = apply_selector(ctx, _make_cfg())
        assert ("sh", "600000") in res2.pool and calls["n"] >= 1, (res2.counts, calls)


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
