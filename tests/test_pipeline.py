"""core/pipeline.py 验收测试（第4单设计 v2.2 A-1 / A-2 / A-3 / A-30 与 §2.2.1 行级哈希）。"""

import inspect
import json
import os
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core import DataError, SqliteMarketReader
from core.context import Ctx
from core.limit_rules import limit_rules_hash, load_limit_rules
from core.pipeline import (
    DirectPhaseSource, PipelineConfig, TradingDaysCache, compute_combo_inputs_hash,
    discover_modules, generate_day, load_combos,
)
from core.signal import Signal
from selector.config import load_config as load_selector_config
from selector.engine import apply_selector
from test_run import RUN_DATE, _make_market, _run_py, _write_limit_rules, _write_selector_config

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _signal_market(tmp):
    """有真实走势的合成 market.db（3000 只 × 140 个交易日，末日 = RUN_DATE）。

    600000~601499 单边上涨、末日放量突破（触发趋势模块）；
    601500~602999 先横盘、近 20 日拉升 25%、再回落约 4% 且末日缩量（触发回踩模块）。
    平价夹具下两个模块都不出信号，A-3 会变成空对空，所以单独造这份数据。
    """
    db = os.path.join(tmp, "market.db")
    conn = sqlite3.connect(db)
    conn.executescript(
        "CREATE TABLE meta_symbol (market TEXT, code TEXT, name TEXT, board TEXT, is_st INTEGER, list_date TEXT);"
        "CREATE TABLE symbol_registry (market TEXT, code TEXT, status TEXT, kind TEXT, first_seen TEXT, last_seen TEXT);"
        "CREATE TABLE daily_kline (market TEXT, code TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount_cents INTEGER);"
        "CREATE TABLE trade_calendar (date TEXT);"
    )
    days = _weekdays_ending(RUN_DATE, 140)
    conn.executemany("INSERT INTO trade_calendar VALUES (?)", [(d,) for d in days])
    meta, reg, kline = [], [], []
    for i in range(3000):
        code = f"{600000 + i:06d}"
        meta.append(("sh", code, code, "main", 0, "2020-01-02"))
        reg.append(("sh", code, "listed", "stock", "2020-01-02", RUN_DATE))
        for j, d in enumerate(days):
            if i < 1500:
                c = 10.0 * (1.004 ** j)
                v = 100.0
                if j == len(days) - 1:
                    c = 10.0 * (1.004 ** (j - 1)) * 1.03   # 突破前 60 日高点
                    v = 150.0                               # 量比 1.5
            else:
                if j < 120:
                    c = 10.0
                elif j <= 133:
                    c = 10.0 + 2.5 * (j - 120) / 13.0       # 20 日窗口内拉升 25%
                else:
                    c = 12.5 - 0.55 * (j - 133) / 6.0       # 自高点回落约 4.4%
                v = 50.0 if j == len(days) - 1 else 100.0
            kline.append(("sh", code, d, c, c, c, c, v, int(c * v * 100)))
    conn.executemany("INSERT INTO meta_symbol VALUES (?,?,?,?,?,?)", meta)
    conn.executemany("INSERT INTO symbol_registry VALUES (?,?,?,?,?,?)", reg)
    conn.executemany("INSERT INTO daily_kline VALUES (?,?,?,?,?,?,?,?,?)", kline)
    # 没有索引时每次按代码取日线都是全表扫描（一次约 17ms × 9000 次），测试会慢到十分钟以上
    conn.execute("CREATE INDEX idx_kline_code_date ON daily_kline (market, code, date)")
    conn.commit()
    conn.close()
    return db


def _weekdays_ending(end, n):
    from datetime import date, timedelta
    d = date.fromisoformat(end)
    out = []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d -= timedelta(days=1)
    return sorted(out)


def _pipeline_cfg(tmp):
    mods = discover_modules(ROOT)
    sentiment_cfg = mods.pop("sentiment")
    combos, combo_hash = load_combos(os.path.join(ROOT, "combos"))
    rules_path = _write_limit_rules(tmp)
    rules = load_limit_rules(rules_path)["rules"]
    with open(rules_path, "rb") as f:
        lr_hash = limit_rules_hash(f.read())
    return PipelineConfig(
        selector_cfg=load_selector_config(_write_selector_config(tmp)), modules=mods,
        sentiment_cfg=sentiment_cfg, combos=combos, combo_hash=combo_hash,
        limit_pct_by_board=rules, limit_rules_hash=lr_hash,
    )


def _select(market, cfg, run_date=RUN_DATE):
    ctx = Ctx(date=run_date, as_of=run_date, freq="1d", clock="test", market=market,
              universe=[], params={}, logger=None, cache=None)
    return apply_selector(ctx, cfg.selector_cfg)


def test_a3_generate_day_equals_run_py_sig_combo():
    """A-3/A-30：同一天，内核输出的前 8 元素 = run.py 落库的 sig_combo；第 9 个可重算复验。"""
    with tempfile.TemporaryDirectory() as tmp:
        db = _signal_market(tmp)
        adb = os.path.join(tmp, "analytics.db")
        p = _run_py(tmp, db, adb)
        assert p.returncode == 0, p.stderr
        out = json.loads(p.stdout)

        cfg = _pipeline_cfg(tmp)
        market = SqliteMarketReader(db)
        try:
            day = generate_day(market, RUN_DATE, RUN_DATE, cfg, _select(market, cfg), DirectPhaseSource())
        finally:
            market.close()

        conn = sqlite3.connect(adb)
        rows = conn.execute(
            "SELECT combo_id, market, code, date, direction, score, confidence, trace_json "
            "FROM sig_combo WHERE run_id=? ORDER BY rowid", (out["run_id"],)).fetchall()
        phase_row = conn.execute(
            "SELECT phase, inputs_hash, thresholds_json FROM sig_phase WHERE run_id=?", (out["run_id"],)).fetchone()
        degraded_json = conn.execute(
            "SELECT degraded_reasons_json FROM sig_run WHERE run_id=?", (out["run_id"],)).fetchone()[0]
        conn.close()

        assert all(len(r) == 9 for r in day.combo_rows)
        # 样本非空：趋势组合取前 20 名，必须真有行，否则下面的相等断言是空对空
        n_trend = sum(1 for r in day.combo_rows if r[0] == "trend_only")
        assert n_trend == 20, n_trend
        assert len(day.module_signals["dip"]) > 0
        assert [tuple(r[:8]) for r in day.combo_rows] == rows
        assert (day.phase, day.phase_inputs_hash, day.phase_thresholds_json) == tuple(phase_row)
        assert list(day.degraded_reasons) == json.loads(degraded_json)
        assert day.combo_summary[0]["top_n"] == out["combos"][0]["top_n"]

        # 第 9 个元素可由 规则哈希 + 池哈希 + 源信号哈希 + 日期 + 阶段 重算
        src_module = {"dip_with_gate": "dip", "trend_only": "trend"}
        for row in day.combo_rows:
            sources = [s for s in day.module_signals[src_module[row[0]]]
                       if (s.market, s.code, s.date) == (row[1], row[2], row[3])]
            assert len(sources) == 1
            gate_phase = day.phase if row[0] == "dip_with_gate" else None
            assert compute_combo_inputs_hash(
                day.rules_hash, day.pool_hash, sources, row[3], gate_phase) == row[8]


def test_a2_pipeline_has_no_storage_dependency():
    """A-2：内核不 import sqlite3、不 import analytics，generate_day 没有 store 参数。"""
    import core.pipeline as pipeline

    src = inspect.getsource(pipeline)
    assert "sqlite3" not in src and "AnalyticsStore" not in src
    assert "store" not in inspect.signature(generate_day).parameters
    assert not hasattr(pipeline, "write_run_bundle")


def test_combo_inputs_hash_formula_and_fail_closed():
    """§2.2.1：公式四要素任一变化哈希即变；源为空或任一源哈希为空 → DataError。"""
    sig = Signal(market="sh", code="600001", date="2026-12-10", direction="long", score=0.9,
                 confidence=0.8, reason="t", module_id="dip", params_hash="p", ttl_days=1,
                 tags=[], inputs_hash="h1")
    base = compute_combo_inputs_hash("r1", "p1", [sig], "2026-12-10", "normal")
    assert base == compute_combo_inputs_hash("r1", "p1", [sig], "2026-12-10", "normal")
    assert base != compute_combo_inputs_hash("r2", "p1", [sig], "2026-12-10", "normal")
    assert base != compute_combo_inputs_hash("r1", "p2", [sig], "2026-12-10", "normal")
    assert base != compute_combo_inputs_hash("r1", "p1", [sig], "2026-12-11", "normal")
    assert base != compute_combo_inputs_hash("r1", "p1", [sig], "2026-12-10", "ferment")
    other = Signal(**{**sig.__dict__, "inputs_hash": "h0"})
    assert base != compute_combo_inputs_hash("r1", "p1", [sig, other], "2026-12-10", "normal")
    # 源集合与顺序无关
    assert (compute_combo_inputs_hash("r1", "p1", [sig, other], "d", None)
            == compute_combo_inputs_hash("r1", "p1", [other, sig], "d", None))

    for bad in ([], [Signal(**{**sig.__dict__, "inputs_hash": None})],
                [sig, Signal(**{**sig.__dict__, "inputs_hash": ""})]):
        try:
            compute_combo_inputs_hash("r1", "p1", bad, "d", None)
            assert False, "缺源必须报错"
        except DataError as e:
            assert "combo_inputs_source_missing" in str(e)
            assert int(e.code) == 1


def test_generate_day_missing_source_hash_fails_closed():
    """模块原始信号缺 inputs_hash → 整个 generate_day 报 DataError(1)，不产出缺源哈希。"""
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_market(tmp, n=3000)
        cfg = _pipeline_cfg(tmp)
        market = SqliteMarketReader(db)
        try:
            sel = _select(market, cfg)

            def fake_run_module(mcfg, ctx):
                if mcfg.id == "sentiment":
                    return SimpleNamespace(phase="normal", inputs_hash="ph", thresholds_json="{}"), 0
                return [Signal(market="sh", code="600000", date=RUN_DATE, direction="long", score=0.9,
                               confidence=0.8, reason="t", module_id=mcfg.id, params_hash="p",
                               ttl_days=1, tags=[], inputs_hash=None)], 0

            with mock.patch("core.pipeline.run_module", fake_run_module):
                try:
                    generate_day(market, RUN_DATE, RUN_DATE, cfg, sel, DirectPhaseSource())
                    assert False, "缺源必须报错"
                except DataError as e:
                    assert "combo_inputs_source_missing" in str(e) and int(e.code) == 1
        finally:
            market.close()


def test_run_cache_equals_direct_trading_days():
    """B13：缓存切片结果与直接调用逐项相同（含 as_of 截止与空区间）。"""
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_market(tmp, n=10)
        market = SqliteMarketReader(db)
        try:
            cache = TradingDaysCache(market)
            calls = [("0000-00-00", "9999-99-99", None), ("2026-11-02", "2026-11-06", None),
                     ("2026-11-02", "2026-11-30", "2026-11-04"), ("2026-11-02", "2026-11-30", RUN_DATE),
                     ("2027-01-01", "2027-01-31", None), ("0001-01-01", "1999-01-01", None)]
            for start, end, as_of in calls:
                assert cache.trading_days(start, end, as_of=as_of) == \
                    market.trading_days(start, end, as_of=as_of), (start, end, as_of)
            assert cache.trading_days("2026-11-02", "2026-11-06")
        finally:
            market.close()


def test_table_phase_source_writes_then_reads_back():
    """实盘阶段来源：写 sig_phase 后回读；表里没有行 → EnvError(2) gate_phase_missing。"""
    # scripts 目录不是包，按路径加载
    import importlib.util
    spec = importlib.util.spec_from_file_location("run_under_test", os.path.join(ROOT, "scripts", "run.py"))
    run_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(run_mod)
    src = run_mod._TablePhaseSource

    writes = []

    class Store:
        def write_phase(self, *a):
            writes.append(a)

        def read_phase(self, run_id, date):
            if not writes:
                raise AssertionError("必须先写后读")
            return "ferment"

    res = SimpleNamespace(phase="normal", inputs_hash="ih", thresholds_json="{}")
    assert src(Store(), "2026-12-10-01", RUN_DATE).resolve(res) == "ferment"
    assert writes == [("2026-12-10-01", RUN_DATE, "normal", "ih", "{}")]

    class EmptyStore:
        def write_phase(self, *a):
            pass

        def read_phase(self, run_id, date):
            from core import EnvError
            raise EnvError(f"gate_phase_missing: sig_phase 无 run_id={run_id} date={date} 的行")

    from core import EnvError
    try:
        src(EmptyStore(), "r", RUN_DATE).resolve(res)
        assert False
    except EnvError as e:
        assert "gate_phase_missing" in str(e) and int(e.code) == 2


def test_combo_inputs_hash_sources_for_all_operators():
    """§2.2.1：交集/加权/并集取原始信号为源；串联取每一步的原始输出；行级哈希逐行可复算。"""
    def sig(code, module, h):
        return Signal(market="sh", code=code, date=RUN_DATE, direction="long", score=0.5,
                      confidence=0.5, reason="r", module_id=module, params_hash="p",
                      ttl_days=1, tags=[], inputs_hash=h)

    raw = {"dip": [sig("600001", "dip", "d1"), sig("600002", "dip", "d2")],
           "trend": [sig("600002", "trend", "t2")]}
    combos = (
        {"combo_id": "ix", "gate": None, "nodes": [{"op": "intersect", "of": ["dip", "trend"]}]},
        {"combo_id": "w", "gate": None, "nodes": [{"op": "weighted", "of": {"dip": 0.4, "trend": 0.6}}]},
        {"combo_id": "u", "gate": None, "nodes": [{"op": "union", "of": ["dip", "trend"]}]},
        {"combo_id": "se", "gate": None, "nodes": [{"op": "series", "steps": ["dip", "trend"]}]},
    )

    def fake_run_module(mcfg, ctx):
        if mcfg.id == "sentiment":
            return SimpleNamespace(phase="normal", inputs_hash="ph", thresholds_json="{}"), 0
        return [s for s in raw[mcfg.id] if (s.market, s.code) in set(ctx.universe)], 0

    cfg = SimpleNamespace(
        selector_cfg=None, modules={"dip": SimpleNamespace(id="dip"), "trend": SimpleNamespace(id="trend")},
        sentiment_cfg=SimpleNamespace(id="sentiment"), combos=combos, combo_hash="c",
        limit_pct_by_board={}, limit_rules_hash="l",
    )
    sel = SimpleNamespace(pool=[("sh", "600001"), ("sh", "600002")], rules_hash="R", pool_hash="P")
    with mock.patch("core.pipeline.run_module", fake_run_module):
        day = generate_day(SimpleNamespace(data_as_of=RUN_DATE), RUN_DATE, RUN_DATE, cfg, sel, DirectPhaseSource())

    got = {(r[0], r[2]): r[8] for r in day.combo_rows}
    h = lambda hashes, phase=None: compute_combo_inputs_hash("R", "P", [sig("600001", "m", x) for x in hashes],
                                                             RUN_DATE, phase)
    assert got[("ix", "600002")] == h(["d2", "t2"])
    assert got[("w", "600001")] == h(["d1"]) and got[("w", "600002")] == h(["d2", "t2"])
    # 并集同票两行在 output 前归并为一行，源是两条原始信号
    assert got[("u", "600001")] == h(["d1"]) and got[("u", "600002")] == h(["d2", "t2"])
    assert sorted(k for k in got if k[0] == "u") == [("u", "600001"), ("u", "600002")]
    # 串联：dip 在全池上跑、trend 只在 dip 输出的票上跑；两步的原始输出都是源
    assert [k for k in got if k[0] == "se"] == [("se", "600002")], "第二步只输出 600002"
    assert got[("se", "600002")] == h(["d2", "t2"]), "两步的原始输出都计入源"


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
