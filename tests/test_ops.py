"""操作层验收测试（第4单设计 v2.4 §10：A-17~A-23 + §5 状态机 + V8 执行完整性）。

全部走合成小库（5 票 × 短窗），CLI 经 importlib 进程内调用 scripts/ops.main，
stdout 单行 JSON 可断言；不触网、不下真实单（首版仅 DryRunAdapter）。
"""

import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
from contextlib import redirect_stdout

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core.analytics import AnalyticsStore  # noqa: E402
from core.errors import DataError  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_feed import FakeSource, TS1, _mk_db, _router  # noqa: E402

spec = importlib.util.spec_from_file_location("ops_cli", os.path.join(ROOT, "scripts", "ops.py"))
ops_cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ops_cli)

RULES_YAML = ("version: '1'\nrules:\n  - {board: main, is_st: null, effective_from: '2020-01-01', limit_pct: 0.10}\n"
              "  - {board: main, is_st: 1, effective_from: '2020-01-01', limit_pct: 0.05}\n"
              "  - {board: gem, is_st: null, effective_from: '2020-01-01', limit_pct: 0.20}\n")


def _rules_file(tmp):
    p = os.path.join(tmp, "rules.yaml")
    with open(p, "w", encoding="utf-8") as f:
        f.write(RULES_YAML)
    return p


CAL = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05", "2024-01-08",
       "2024-01-09", "2024-01-10", "2024-01-11", "2024-01-12", "2024-01-15", "2024-01-16"]
SIG_D, EXEC_D = "2024-01-12", "2024-01-15"


def _market(tmp, drop_exec_bar=False):
    db = os.path.join(tmp, "market.db")
    c = sqlite3.connect(db)
    c.executescript("CREATE TABLE meta_symbol (market TEXT, code TEXT, name TEXT, board TEXT, is_st INTEGER, list_date TEXT);"
                    "CREATE TABLE daily_kline (market TEXT, code TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount_cents INTEGER);"
                    "CREATE TABLE trade_calendar (date TEXT);")
    c.executemany("INSERT INTO trade_calendar VALUES (?)", [(d,) for d in CAL])
    codes = [("sh", "600001", "main"), ("sh", "600002", "main"), ("sz", "300003", "gem"),
             ("bj", "920001", "bse"), ("sh", "600005", "main")]
    for m, code, board in codes:
        c.execute("INSERT INTO meta_symbol VALUES (?,?,?,?,?,?)", (m, code, code, board, 0, "2020-01-02"))
        for d in CAL:
            if drop_exec_bar and code == "600005" and d >= EXEC_D:
                continue
            px = 10.0 if d != EXEC_D else 10.05          # 执行日 0.5% 偏离 <3% 容差
            c.execute("INSERT INTO daily_kline VALUES (?,?,?,?,?,?,?,?,?)",
                      (m, code, d, px, px, px, px, 400000.0, int(px * 400000 * 100)))
    c.commit(); c.close()
    return db


def _analytics(tmp, run=True, combos=None):
    db = os.path.join(tmp, "analytics.db")
    st = AnalyticsStore(db)
    st.apply_migrations()
    if run:
        st.conn.execute(
            "INSERT INTO sig_run VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("r1", "v", "p", "c", "u", "l", SIG_D, "cfg", "ok", "[]", "t", "t", SIG_D))
        for combo, m, code in (combos or [("cmbo1", "sh", "600001"), ("cmbo1", "sh", "600002")]):
            st.conn.execute(
                "INSERT INTO sig_combo (run_id, combo_id, market, code, date, direction, score, confidence, trace_json) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                ("r1", combo, m, code, SIG_D, "long", 0.8, 0.7, "{}"))
        st.conn.commit()
    p = os.path.join(tmp, "positions.yaml")
    with open(p, "w", encoding="utf-8") as f:
        f.write("as_of: 2024-01-12\ncapital_cents: 1000000000000\npositions: []\n")
    return st, db, p


def _run_cli(argv):
    buf = io = __import__("io").StringIO()
    with redirect_stdout(buf):
        rc = ops_cli.main(argv)
    return rc, json.loads(buf.getvalue().strip().splitlines()[-1])


def _base(adb):
    return ["--analytics-db", adb]


def test_A17_gate1_reject_has_no_risk2_and_order_locked():
    """A-17：闸一拒绝 → risk2_json IS NULL；闸二只在 risk_passed 后执行。"""
    with tempfile.TemporaryDirectory() as tmp:
        st, adb, pos = _analytics(tmp, combos=[("c", "sh", "600001"), ("c", "bj", "920001")])
        mkt = _market(tmp)
        rc, out = _run_cli(_base(adb) + ["plan", "--run-id", "r1", "--positions", pos, "--market-db", mkt])
        assert rc == 0, out
        assert len(out["intents"]) == 1 and len(out["rejected"]) == 1, out
        rej = out["rejected"][0]
        assert rej["reason"] == "board_not_supported", rej
        row = st.conn.execute("SELECT status, risk2_json, reject_reason FROM auth_intent "
                              "WHERE market='bj'").fetchone()
        assert row["status"] == "rejected" and row["risk2_json"] is None, dict(row)
        ok = st.conn.execute("SELECT risk2_json, status FROM auth_intent WHERE market='sh'").fetchone()
        assert ok["status"] == "risk_passed" and ok["risk2_json"] is None, dict(ok)  # 未执行前无闸二结果
        st.close()


def test_A18_per_order_default_window_and_no_skip_arg():
    """A-18：无 ACTIVE grant → waiting_confirm，窗口后 expired；CLI 不存在跳过参数。"""
    with tempfile.TemporaryDirectory() as tmp:
        st, adb, pos = _analytics(tmp)
        mkt = _market(tmp)
        _run_cli(_base(adb) + ["plan", "--run-id", "r1", "--positions", pos, "--market-db", mkt])
        rc, out = _run_cli(_base(adb) + ["execute", "--exec-date", EXEC_D,
                                         "--positions", pos, "--market-db", mkt, "--limit-rules", _rules_file(tmp)])
        assert rc == 0 and out["executed"] == [] and any(
            x["reason"] == "waiting_confirm" for x in out["rejected"]), out
        st.conn.execute("UPDATE auth_intent SET created_at='2024-01-15T09:00:00', "
                        "expires_at='2024-01-15T09:03:00'")   # 180s 确认窗已过
        st.conn.commit()
        rc, out = _run_cli(_base(adb) + ["execute", "--exec-date", EXEC_D,
                                         "--positions", pos, "--market-db", mkt, "--limit-rules", _rules_file(tmp)])
        row = st.conn.execute("SELECT status, reject_reason FROM auth_intent").fetchone()
        assert row["status"] == "expired" and row["reject_reason"] == "confirm_timeout", dict(row)
        # 门禁 P30：过期窗口的 confirm 必须被拒（不能靠 CLI 迟到放行绕过人工闸超时）
        iid0 = st.conn.execute("SELECT intent_id FROM auth_intent LIMIT 1").fetchone()[0]
        st.conn.execute("UPDATE auth_intent SET status='waiting_confirm', expires_at='2024-01-15T09:03:00' "
                        "WHERE intent_id=?", (iid0,))
        st.conn.commit()
        rc, o = _run_cli(_base(adb) + ["confirm", "--intent-id", iid0, "--yes"])
        assert rc == 1 and "confirm_window_elapsed" in o["error"], (rc, o)
        try:
            _run_cli(_base(adb) + ["execute", "--positions", pos, "--market-db", mkt, "--skip-confirm"])
            assert False, "跳过参数必须不存在"
        except SystemExit as e:
            assert e.code == 2
        st.close()


def test_A18b_confirm_path_confirmed():
    """per_order 人工确认链：waiting_confirm --(confirm --yes)--> confirmed → execute 下单。"""
    with tempfile.TemporaryDirectory() as tmp:
        st, adb, pos = _analytics(tmp)
        mkt = _market(tmp)
        _, out = _run_cli(_base(adb) + ["plan", "--run-id", "r1", "--positions", pos, "--market-db", mkt])
        iid = out["intents"][0]["intent_id"]
        _run_cli(_base(adb) + ["execute", "--exec-date", EXEC_D, "--positions", pos, "--market-db", mkt, "--limit-rules", _rules_file(tmp)])
        from datetime import datetime, timedelta, timezone
        st.conn.execute("UPDATE auth_intent SET status='waiting_confirm', expires_at=? WHERE intent_id=?",
                        ((datetime.now(timezone.utc) + timedelta(seconds=120)).strftime("%Y-%m-%dT%H:%M:%S"), iid))
        st.conn.commit()
        rc, o = _run_cli(_base(adb) + ["confirm", "--intent-id", iid, "--yes"])
        assert rc == 0 and o["status"] == "confirmed", o
        rc, out = _run_cli(_base(adb) + ["execute", "--exec-date", EXEC_D,
                                         "--positions", pos, "--market-db", mkt, "--limit-rules", _rules_file(tmp)])
        assert rc == 0 and len(out["executed"]) == 1, out
        n = st.conn.execute("SELECT COUNT(*) FROM exec_audit WHERE action='place' AND intent_id=?",
                           (iid,)).fetchone()[0]
        assert n == 1, n
        st.close()


def test_A19_grant_wider_than_risk_exit1():
    """A-19：授权上限宽于风控硬上限 → exit 1 grant_wider_than_risk。"""
    with tempfile.TemporaryDirectory() as tmp:
        st, adb, pos = _analytics(tmp)
        rc, out = _run_cli(_base(adb) + [
            "grant", "--grant-date", EXEC_D, "--profile", "balanced",
            "--single-max-cents", "900000000000000", "--gross-max-cents", "10",
            "--positions", pos])
        assert rc == 1 and "grant_wider_than_risk" in out["error"], (rc, out)
        st.close()


def test_A19b_daily_grant_passes_manual_gate():
    """grant ACTIVE 时 risk_passed 直接过人工闸（走全迁移链）并 executed。"""
    with tempfile.TemporaryDirectory() as tmp:
        st, adb, pos = _analytics(tmp)
        mkt = _market(tmp)
        rc, g = _run_cli(_base(adb) + ["grant", "--grant-date", EXEC_D, "--profile", "balanced",
                                       "--single-max-cents", "100000000", "--gross-max-cents", "7900000000",
                                       "--equity-cents", "10000000000"])
        assert rc == 0, g
        _run_cli(_base(adb) + ["plan", "--run-id", "r1", "--positions", pos, "--market-db", mkt])
        rc, out = _run_cli(_base(adb) + ["execute", "--exec-date", EXEC_D,
                                         "--positions", pos, "--market-db", mkt, "--limit-rules", _rules_file(tmp)])
        assert rc == 0 and len(out["executed"]) == 2, out
        aud = [r["action"] for r in st.conn.execute(
            "SELECT action FROM audit_log WHERE action LIKE 'intent_%' ORDER BY rowid")]
        assert aud.count("intent_risk_passed_to_waiting_confirm") == 2
        assert aud.count("intent_waiting_confirm_to_confirmed") == 2, aud
        st.close()


def test_A20_plan_idempotent():
    """A-20：同 run 重复 plan → 1 行、intent_id 相同。"""
    with tempfile.TemporaryDirectory() as tmp:
        st, adb, pos = _analytics(tmp)
        mkt = _market(tmp)
        _, o1 = _run_cli(_base(adb) + ["plan", "--run-id", "r1", "--positions", pos, "--market-db", mkt])
        _, o2 = _run_cli(_base(adb) + ["plan", "--run-id", "r1", "--positions", pos, "--market-db", mkt])
        assert [i["intent_id"] for i in o1["intents"]] == [i["intent_id"] for i in o2["intents"]]
        assert st.conn.execute("SELECT COUNT(*) FROM auth_intent").fetchone()[0] == 2, "两票各 1 行"
        st.close()


def test_A21_breaker_streak_halt_and_resume_next_day():
    """A-21：连续 3 次闸二拒绝（价格偏离）→ HALTED；当日 resume exit 1；冷却+次日+--yes → 新 GRANTED + cooled_down。"""
    with tempfile.TemporaryDirectory() as tmp:
        st, adb, pos = _analytics(tmp, combos=[("c", "sh", "600001"), ("c", "sh", "600002"),
                                               ("c", "sh", "600005")])
        mkt = _market(tmp)
        rc, g = _run_cli(_base(adb) + ["grant", "--grant-date", EXEC_D, "--profile", "balanced",
                                       "--single-max-cents", "100000000", "--gross-max-cents", "7900000000",
                                       "--equity-cents", "10000000000"])
        assert rc == 0, g
        rc, o = _run_cli(_base(adb) + ["plan", "--run-id", "r1", "--positions", pos, "--market-db", mkt])
        assert rc == 0 and len(o["intents"]) == 3, o
        for _ in range(2):
            _run_cli(_base(adb) + ["execute", "--exec-date", EXEC_D,
                                   "--positions", pos, "--market-db", mkt, "--limit-rules", _rules_file(tmp)])
        # 注入第 3 次偏离拒绝（同票重置再拒），凑足尾部连续 3
        st.conn.execute("UPDATE auth_intent SET status='confirmed', reject_reason=NULL, risk2_json=NULL, "
                        "created_at=? WHERE status='executed'", ("2024-01-15T09:30:00",))
        st.conn.commit()
        mc = sqlite3.connect(mkt)   # 行情改在 market.db：执行日开盘 +15% → 全部 price_deviation 拒绝
        mc.execute("UPDATE daily_kline SET open=11.5 WHERE date=?", (EXEC_D,))
        mc.commit(); mc.close()
        _run_cli(_base(adb) + ["execute", "--exec-date", EXEC_D, "--positions", pos, "--market-db", mkt, "--limit-rules", _rules_file(tmp)])
        row = st.conn.execute("SELECT status, halt_reason FROM auth_grant").fetchone()
        assert row["status"] == "HALTED" and row["halt_reason"] == "risk2_streak", dict(row)
        from ops import auth as AUTH
        try:  # 当日复位（同一业务日）必须被拒——直接函数级以 halted 当时点验证
            AUTH.resume(st.conn, g["grant_id"], lambda: "2024-01-15T23:59:59", yes=True)
            assert False, "当日 resume 应 DataError"
        except DataError as e:
            assert "halted_same_day" in str(e), str(e)
        st.conn.execute("UPDATE auth_grant SET halted_at='2024-01-14T15:00:00', "
                        "cooldown_until='2024-01-14T15:30:00' WHERE status='HALTED'")
        st.conn.commit()
        rc, out = _run_cli(_base(adb) + ["resume", "--grant-id", g["grant_id"]])
        assert rc == 1 and "resume_requires_yes" in out["error"], (rc, out)
        rc, out = _run_cli(_base(adb) + ["resume", "--grant-id", g["grant_id"], "--yes"])
        assert rc == 0 and out["status"] == "ACTIVE", out
        aud = st.conn.execute("SELECT COUNT(*) FROM audit_log WHERE action='cooled_down'").fetchone()[0]
        assert aud == 1, aud
        st.close()


def test_A22_dry_run_zero_side_effects_one_place_each():
    """A-22：每 executed 意图恰 1 行 place 审计；适配器模块零外部副作用（静态核）。"""
    src = open(os.path.join(ROOT, "ops", "adapters", "dry_run.py"), encoding="utf-8").read()
    for banned in ("subprocess", "socket", "requests", "urllib", "open("):
        assert banned not in src, banned
    with tempfile.TemporaryDirectory() as tmp:
        st, adb, pos = _analytics(tmp)
        mkt = _market(tmp)
        _run_cli(_base(adb) + ["grant", "--grant-date", EXEC_D, "--profile", "balanced",
                               "--single-max-cents", "100000000", "--gross-max-cents", "7900000000",
                               "--equity-cents", "10000000000"])
        _run_cli(_base(adb) + ["plan", "--run-id", "r1", "--positions", pos, "--market-db", mkt])
        rc, out = _run_cli(_base(adb) + ["execute", "--exec-date", EXEC_D,
                                         "--positions", pos, "--market-db", mkt, "--limit-rules", _rules_file(tmp)])
        assert rc == 0 and len(out["executed"]) == 2, out
        rows = st.conn.execute("SELECT intent_id, COUNT(*) c FROM exec_audit GROUP BY intent_id").fetchall()
        assert all(r["c"] == 1 for r in rows) and len(rows) == 2, [dict(r) for r in rows]
        assert st.conn.execute("SELECT COUNT(*) FROM exec_audit WHERE action='place' AND adapter='dry_run'").fetchone()[0] == 2
        st.close()


def test_A23_exec_data_unavailable_fail_closed():
    """A-23：执行日无 bar → rejected exec_data_unavailable，不退回旧数据、不计熔断。"""
    with tempfile.TemporaryDirectory() as tmp:
        st, adb, pos = _analytics(tmp, combos=[("c", "sh", "600005")])
        mkt = _market(tmp, drop_exec_bar=True)
        rc, g = _run_cli(_base(adb) + ["grant", "--grant-date", EXEC_D, "--profile", "balanced",
                                       "--single-max-cents", "100000000", "--gross-max-cents", "7900000000",
                                       "--equity-cents", "10000000000"])
        assert rc == 0, g
        _run_cli(_base(adb) + ["plan", "--run-id", "r1", "--positions", pos, "--market-db", mkt])
        rc, out = _run_cli(_base(adb) + ["execute", "--exec-date", EXEC_D,
                                         "--positions", pos, "--market-db", mkt, "--limit-rules", _rules_file(tmp)])
        assert rc == 0 and any(x["reason"] == "exec_data_unavailable" for x in out["rejected"]), out
        gr = st.conn.execute("SELECT status FROM auth_grant").fetchone()
        assert gr["status"] == "ACTIVE", "环境类拒绝不得触发熔断"
        st.close()


def test_V8_exec_integrity_halts_and_blocks():
    """V8：已执行但无 place 审计 → 当日后续一律拒绝 + ACTIVE grant 置 HALTED(exec_integrity)。"""
    with tempfile.TemporaryDirectory() as tmp:
        st, adb, pos = _analytics(tmp)
        mkt = _market(tmp)
        rc, g = _run_cli(_base(adb) + ["grant", "--grant-date", EXEC_D, "--profile", "balanced",
                                       "--single-max-cents", "100000000", "--gross-max-cents", "7900000000",
                                       "--equity-cents", "10000000000"])
        _run_cli(_base(adb) + ["plan", "--run-id", "r1", "--positions", pos, "--market-db", mkt])
        st.conn.execute("UPDATE auth_intent SET status='executed', executed_at=? WHERE rowid=1",
                        (f"{EXEC_D}T10:00:00",))   # 伪造 executed 无 place 审计
        st.conn.commit()
        rc, out = _run_cli(_base(adb) + ["execute", "--exec-date", EXEC_D,
                                         "--positions", pos, "--market-db", mkt, "--limit-rules", _rules_file(tmp)])
        assert rc == 0 and out["halted"] is True, out
        assert any(x["reason"] == "exec_integrity_violation" for x in out["rejected"]) or out["executed"] == []
        gr = st.conn.execute("SELECT status, halt_reason FROM auth_grant").fetchone()
        assert gr["status"] == "HALTED" and gr["halt_reason"] == "exec_integrity", dict(gr)
        # 已有意图状态未被改写（裁定案 1）
        n = st.conn.execute("SELECT COUNT(*) FROM auth_intent WHERE status='executed'").fetchone()[0]
        assert n == 1
        st.close()


def test_state_machine_illegal_and_manual_sell():
    """非法迁移 DataError；manual_sell_intent：reason=manual、inputs=positions_hash（V13/V20）。"""
    from ops import auth as A
    from ops.plan import manual_sell_intent
    with tempfile.TemporaryDirectory() as tmp:
        st, adb, pos = _analytics(tmp, run=False)
        try:
            A.intent_transition(st.conn, "x", "intent", "executed", lambda: "t")
            assert False
        except DataError:
            pass
        posd = {"as_of": SIG_D, "capital_cents": 10 ** 12,
                "positions": [{"market": "sh", "code": "600001", "qty": 500,
                               "buy_date": "2024-01-10", "buy_price": 10.0}], "hash": "ph1"}
        from core.backtest.matching import Sizing
        sz = Sizing(0.2, 5, 100, 10 ** 15, 0.05)
        from ops.risk import load_risk
        risk_cfg = load_risk(os.path.join(ROOT, "ops", "risk.yaml"))
        it, rej = manual_sell_intent(st.conn, "sh", "600001", 300, EXEC_D, "2024-01-16",
                                     posd, risk_cfg, sz, {("sh", "600001"): "main"},
                                     {("sh", "600001"): 10.0}, lambda: "2024-01-15T09:00:00")
        assert rej is None, rej
        assert it.risk1["positions_hash"] == "ph1"
        st.close()


def test_gate_H1_halted_rejects_waiting_confirm():
    """门禁#1：halted 分支必须能拒绝 waiting_confirm 意图（旧缺边 → DataError 崩）。"""
    with tempfile.TemporaryDirectory() as tmp:
        st, adb, pos = _analytics(tmp)
        mkt = _market(tmp)
        _run_cli(_base(adb) + ["plan", "--run-id", "r1", "--positions", pos, "--market-db", mkt])
        st.conn.execute("UPDATE auth_intent SET status='waiting_confirm', "
                        "expires_at='2999-01-01T00:00:00'")   # 窗内 waiting
        st.conn.execute("UPDATE auth_intent SET status='executed', executed_at=? WHERE rowid=(SELECT MIN(rowid) FROM auth_intent)",
                        (f"{EXEC_D}T10:00:00",))              # 伪造 V8 违规触发 halted
        st.conn.commit()
        rc, out = _run_cli(_base(adb) + ["execute", "--exec-date", EXEC_D,
                                         "--positions", pos, "--market-db", mkt,
                                         "--limit-rules", _rules_file(tmp)])
        assert rc == 0, out
        row = st.conn.execute("SELECT status, reject_reason FROM auth_intent WHERE status IN ('waiting_confirm','rejected') "
                              "ORDER BY rowid DESC LIMIT 1").fetchone()
        assert row["status"] == "rejected" and row["reject_reason"] == "exec_integrity_violation", dict(row)
        st.close()


def test_gate_H2_sell_reduces_exposure_and_caps_at_position():
    """门禁#2：超限存量票的减仓卖必须放行；qty>持仓 → sell_exceeds_position。"""
    import json as _json
    from ops.risk import gate_one
    from ops.plan import OrderIntent
    risk_cfg = {"single_max_pct": 0.05, "gross_max_pct": 0.1, "max_orders_per_day": 8,
                "intent_ttl_days": 1}
    lc = {("sh", "600001"): 12.0}
    posd = {"as_of": SIG_D, "capital_cents": 10 ** 8,
            "positions": [{"market": "sh", "code": "600001", "qty": 100000,
                           "buy_date": "2024-01-10", "buy_price": 10.0}], "hash": "ph"}

    def mk(side, qty):
        return OrderIntent(intent_id="i", run_id="r", signal_id="s", combo_id=None,
                           market="sh", code="600001", side=side, qty=qty, order_type="market",
                           limit_price=None, band=(), signal_date=SIG_D, exec_date=EXEC_D,
                           expire_date="2024-01-16", reason="manual", score=1.0, confidence=1.0,
                           ref_close=12.0, lot_size=100)
    checks, rej = gate_one(mk("buy", 50000), risk_cfg, posd, lc, None, 0, "main")
    assert rej in ("single_position_cap", "gross_position_cap"), (checks, rej)   # 存量已超限，加仓拒
    checks, rej = gate_one(mk("sell", 99000), risk_cfg, posd, lc, None, 0, "main")
    assert rej is None, (checks, rej)                                           # 减仓卖放行
    checks, rej = gate_one(mk("sell", 200000), risk_cfg, posd, lc, None, 0, "main")
    assert rej == "sell_exceeds_position", (checks, rej)                        # 超持仓拒


def test_gate_H4_empty_window_not_source_failure():
    """门禁#4：区间全空（停牌/上市前）→ 合法空结果，不记失败连败；部分缺票仍算源缺陷。"""
    class EmptySrc(FakeSource):
        def fetch(self, symbols, start, end, freq):
            return []
    db = _mk_db()
    try:
        a, b = EmptySrc(provider="A"), EmptySrc(provider="B")
        r, _ = _router({"A": a, "B": b}, db=db)
        res = r.bars([("sz", "000001")], "s", "e", "1min")
        assert res.bars == [] and res.state == "PRIMARY", res
        assert r._fails["A"] == 0 and "A" not in r._cooling, r._fails
        # 非空但缺票 → 仍失败
        c = FakeSource(provider="A", bar_ts_list=TS1, fail_seq=["rowcount"])
        d = FakeSource(provider="B", bar_ts_list=TS1)
        r2, _ = _router({"A": c, "B": d}, db=_mk_db())
        out = r2.bars([("sz", "000001"), ("sz", "000002")], "s", "e", "1min")
        assert "A_failed" in out.degraded_reasons, out.degraded_reasons
    finally:
        os.remove(db)


def test_gate_H8_confirm_window_anchored_at_waiting_entry():
    """门禁#8：确认窗锚在 waiting_confirm 进入时刻——plan 当天晚些执行不得已过期。"""
    with tempfile.TemporaryDirectory() as tmp:
        st, adb, pos = _analytics(tmp, combos=[("c", "sh", "600001")])
        mkt = _market(tmp)
        _run_cli(_base(adb) + ["plan", "--run-id", "r1", "--positions", pos, "--market-db", mkt])
        st.conn.execute("UPDATE auth_intent SET created_at='2020-01-01T00:00:00'")  # plan 很久以前
        st.conn.commit()
        rc, out = _run_cli(_base(adb) + ["execute", "--exec-date", EXEC_D,
                                         "--positions", pos, "--market-db", mkt,
                                         "--limit-rules", _rules_file(tmp)])
        row = st.conn.execute("SELECT status, expires_at FROM auth_intent").fetchone()
        assert row["status"] == "waiting_confirm", dict(row)     # 未被立即判死
        assert str(row["expires_at"]).startswith("2024-01-15"), row  # 锚=ref_now+180s 而非 created_at
        st.close()


def test_H2_halted_grant_rejects_remaining():
    """门禁 H2：当日授权已 HALTED 时，执行不再降级 per_order，一律 rejected(circuit_breaker_halted) 并记 grant_id。"""
    with tempfile.TemporaryDirectory() as tmp:
        st, adb, pos = _analytics(tmp)
        mkt = _market(tmp)
        rc, g = _run_cli(_base(adb) + ["grant", "--grant-date", EXEC_D, "--profile", "balanced",
                                       "--single-max-cents", "100000000", "--gross-max-cents", "7900000000",
                                       "--equity-cents", "10000000000"])
        _run_cli(_base(adb) + ["plan", "--run-id", "r1", "--positions", pos, "--market-db", mkt])
        rc, h = _run_cli(_base(adb) + ["halt", "--grant-id", g["grant_id"], "--reason", "manual_x",
                                       "--risk", os.path.join(ROOT, "ops", "risk.yaml")])
        assert rc == 0 and h["reason"] == "manual_x", h   # 顺带验 N45 reason 透传
        rc, out = _run_cli(_base(adb) + ["execute", "--exec-date", EXEC_D,
                                        "--positions", pos, "--market-db", mkt,
                                        "--limit-rules", _rules_file(tmp)])
        assert rc == 0 and out["executed"] == [], out
        rows = st.conn.execute("SELECT status, reject_reason, grant_id FROM auth_intent").fetchall()
        assert all(r["status"] == "rejected" and r["reject_reason"] == "circuit_breaker_halted"
                   and r["grant_id"] == g["grant_id"] for r in rows), [dict(r) for r in rows]
        st.close()


def test_N33_double_grant_rejected():
    """门禁 N33：同日重复 grant → exit1 grant_already_active（防双 ACTIVE 放行）。"""
    with tempfile.TemporaryDirectory() as tmp:
        st, adb, pos = _analytics(tmp)
        a1 = _run_cli(_base(adb) + ["grant", "--grant-date", EXEC_D, "--profile", "balanced",
                                    "--single-max-cents", "1000000", "--gross-max-cents", "7000000000",
                                    "--equity-cents", "10000000000"])
        assert a1[0] == 0, a1
        rc, o = _run_cli(_base(adb) + ["grant", "--grant-date", EXEC_D, "--profile", "balanced",
                                       "--single-max-cents", "1000000", "--gross-max-cents", "7000000000",
                                       "--equity-cents", "10000000000"])
        assert rc == 1 and "grant_already_active" in o["error"], (rc, o)
        st.close()


def test_N19_exec_audit_action_check():
    """门禁 N19：exec_audit.action CHECK 枚举生效，非法值拒。"""
    import sqlite3 as _s3
    db = _mk_db()
    try:
        st = _s3.connect(db)
        st.executescript(open(os.path.join(ROOT, "migrations", "0007_ops_auth.sql"),
                              encoding="utf-8").read())
        try:
            st.execute("INSERT INTO exec_audit (intent_id, adapter, action, ts) VALUES('i','a','hack','t')")
            assert False, "非法 action 应被 CHECK 拒绝"
        except _s3.IntegrityError:
            pass
        st.close()
    finally:
        os.remove(db)


def test_H19_grant_market_equity():
    """门禁21#19：有持仓必须市值估值；--equity-cents 偏差>5% 拒；缺 market-db 拒。"""
    with tempfile.TemporaryDirectory() as tmp:
        st, adb, _ = _analytics(tmp)
        mkt = _market(tmp)
        pos = os.path.join(tmp, "pos.yaml")
        with open(pos, "w", encoding="utf-8") as f:
            f.write("as_of: 2024-01-12\ncapital_cents: 10000000000\npositions:\n"
                    "  - {market: sh, code: '600001', qty: 100000, buy_date: 2024-01-02, buy_price: 5.0}\n")
        rc, o = _run_cli(_base(adb) + ["grant", "--grant-date", SIG_D, "--profile", "balanced",
                                       "--single-max-cents", "100", "--gross-max-cents", "100",
                                       "--positions", pos])
        assert rc == 1 and "grant_needs_market" in o["error"], (rc, o)
        rc, o = _run_cli(_base(adb) + ["grant", "--grant-date", SIG_D, "--profile", "balanced",
                                       "--single-max-cents", "100000000", "--gross-max-cents", "7000000000",
                                       "--positions", pos, "--market-db", mkt])
        assert rc == 0 and o["equity_cents"] == 10000000000 + 100000 * 10.0 * 100, o
        st.conn.execute("DELETE FROM auth_grant"); st.conn.commit()   # 换案例，避开同日 busy 守卫
        rc, o = _run_cli(_base(adb) + ["grant", "--grant-date", SIG_D, "--profile", "balanced",
                                       "--single-max-cents", "100000000", "--gross-max-cents", "7000000000",
                                       "--positions", pos, "--market-db", mkt, "--equity-cents", "20000000000"])
        assert rc == 1 and "grant_equity_mismatch" in o["error"], (rc, o)
        st.close()


def test_H20_halted_grant_blocks_same_day_regrant():
    """门禁21#20：halt 后同日重跑 grant 必须拒（含 HALTED），只能走 resume。"""
    with tempfile.TemporaryDirectory() as tmp:
        st, adb, pos = _analytics(tmp)
        rc, g = _run_cli(_base(adb) + ["grant", "--grant-date", EXEC_D, "--profile", "balanced",
                                       "--single-max-cents", "100000000", "--gross-max-cents", "7000000000",
                                       "--equity-cents", "10000000000"])
        assert rc == 0, g
        rc, h = _run_cli(_base(adb) + ["halt", "--grant-id", g["grant_id"], "--reason", "x1",
                                       "--risk", os.path.join(ROOT, "ops", "risk.yaml")])
        assert rc == 0, h
        rc, o = _run_cli(_base(adb) + ["grant", "--grant-date", EXEC_D, "--profile", "balanced",
                                       "--single-max-cents", "100000000", "--gross-max-cents", "7000000000",
                                       "--equity-cents", "10000000000"])
        assert rc == 1 and "grant_already_active" in o["error"] and "HALTED" in o["error"], (rc, o)
        st.close()


def test_M17_expires_normalized_and_rejected():
    """门禁21#17：纯日期 expires-at 归一到 T23:59:59；非法串拒 grant_expires_invalid。"""
    with tempfile.TemporaryDirectory() as tmp:
        st, adb, pos = _analytics(tmp)
        rc, g = _run_cli(_base(adb) + ["grant", "--grant-date", EXEC_D, "--profile", "balanced",
                                       "--single-max-cents", "100000000", "--gross-max-cents", "7000000000",
                                       "--equity-cents", "10000000000", "--expires-at", "2099-01-01"])
        assert rc == 0, g
        row = st.conn.execute("SELECT expires_at FROM auth_grant").fetchone()
        assert str(row["expires_at"])[:19] == "2099-01-01T23:59:59", dict(row)
        rc, o = _run_cli(_base(adb) + ["grant", "--grant-date", "2030-06-06", "--profile", "balanced",
                                       "--single-max-cents", "100000000", "--gross-max-cents", "7000000000",
                                       "--equity-cents", "10000000000", "--expires-at", "next-tuesday"])
        assert rc == 1 and "grant_expires_invalid" in o["error"], (rc, o)
        st.close()


def test_M9_positions_code_must_be_str():
    """门禁21#8/9：YAML 裸 code 会变 int、非规范日期串破坏字典序——都必须拒。"""
    from ops.positions import load_positions
    with tempfile.TemporaryDirectory() as tmp:
        p = os.path.join(tmp, "p.yaml")
        with open(p, "w", encoding="utf-8") as f:
            f.write("as_of: 2024-01-12\ncapital_cents: 100\npositions:\n"
                    "  - {market: sh, code: 000001, qty: 100, buy_date: 2024-01-02, buy_price: 1.0}\n")
        try:
            load_positions(p)
            raise AssertionError("裸 int code 应拒")
        except Exception as e:
            assert "6 位数字字符串" in str(e), e
        with open(p, "w", encoding="utf-8") as f:
            f.write("as_of: 2024-01-12\ncapital_cents: 100\npositions:\n"
                    "  - {market: sh, code: '600001', qty: 1, buy_date: 20240102, buy_price: 1.0}\n")
        try:
            load_positions(p)
            raise AssertionError("基本格式日期应拒")
        except Exception as e:
            # 裸 20240102 被 YAML 解析成 int——先落「必须为日期串」守卫（同拒绝语义）
            assert "非合法 ISO 日期" in str(e) or "必须为日期串" in str(e), e


def test_H22_expired_window_never_confirmed_by_grant():
    """门禁23#22（H1）：per_order 窗口已过的 waiting_confirm 不得借 ACTIVE 授权转正——
    只能 expired（A-18），过期单绝不送适配器。"""
    with tempfile.TemporaryDirectory() as tmp:
        st, adb, pos = _analytics(tmp)
        mkt = _market(tmp)
        _run_cli(_base(adb) + ["plan", "--run-id", "r1", "--positions", pos, "--market-db", mkt])
        rl = _rules_file(tmp)
        rc, o = _run_cli(_base(adb) + ["execute", "--exec-date", EXEC_D, "--positions", pos,
                                       "--market-db", mkt, "--limit-rules", rl])
        assert rc == 0 and all(x["reason"] == "waiting_confirm" for x in o["rejected"]), o
        st.conn.execute("UPDATE auth_intent SET expires_at='2024-01-15T09:03:00'")
        st.conn.commit()
        rc, g = _run_cli(_base(adb) + ["grant", "--grant-date", EXEC_D, "--profile", "balanced",
                                       "--single-max-cents", "100000000", "--gross-max-cents", "7000000000",
                                       "--positions", pos, "--equity-cents", "10000000000"])
        assert rc == 0, g
        rc, o = _run_cli(_base(adb) + ["execute", "--exec-date", EXEC_D, "--positions", pos,
                                       "--market-db", mkt, "--limit-rules", rl])
        assert rc == 0 and o["executed"] == [], o
        statuses = {r["status"] for r in st.conn.execute("SELECT status FROM auth_intent")}
        assert statuses == {"expired"}, statuses   # sweep 归位，无一 confirmed/executed
        st.close()


def test_H23_adapter_error_breaks_whole_batch():
    """门禁23#23（H2）：place 抛异常=熔断信号——HALT 授权 + 本批剩余不再送适配器。"""
    from ops.adapters.dry_run import DryRunAdapter
    orig = DryRunAdapter.place
    def boom(self, intent, clock):
        raise RuntimeError("broker down")
    DryRunAdapter.place = boom
    try:
        with tempfile.TemporaryDirectory() as tmp:
            st, adb, pos = _analytics(tmp)
            mkt = _market(tmp)
            _run_cli(_base(adb) + ["plan", "--run-id", "r1", "--positions", pos, "--market-db", mkt])
            rc, g = _run_cli(_base(adb) + ["grant", "--grant-date", EXEC_D, "--profile", "balanced",
                                           "--single-max-cents", "100000000", "--gross-max-cents", "7000000000",
                                           "--positions", pos, "--equity-cents", "10000000000"])
            assert rc == 0, g
            rc, o = _run_cli(_base(adb) + ["execute", "--exec-date", EXEC_D, "--positions", pos,
                                           "--market-db", mkt, "--limit-rules", _rules_file(tmp)])
            assert rc == 0 and o["executed"] == [] and o["halted"] is True, o
            reasons = {x["reason"] for x in o["rejected"]}
            assert reasons == {"adapter_error", "circuit_breaker_halted"} or \
                reasons == {"adapter_error", "exec_integrity_violation"}, reasons
            gr = st.conn.execute("SELECT status, halt_reason FROM auth_grant").fetchone()
            assert gr["status"] == "HALTED" and gr["halt_reason"] == "exec_integrity", dict(gr)
            n_exec = st.conn.execute("SELECT COUNT(*) c FROM exec_audit WHERE action='place'").fetchone()["c"]
            assert n_exec == 0, n_exec   # 异常后无任何 place 落审计（含首单在异常前也无成功 place）
            st.close()
    finally:
        DryRunAdapter.place = orig


def test_L9_explicit_empty_plan_is_not_full_batch():
    """门禁23#9（L9）：--plan ""（未设 shell 变量的常态）必须报错而非全量执行。"""
    with tempfile.TemporaryDirectory() as tmp:
        st, adb, pos = _analytics(tmp)
        mkt = _market(tmp)
        _run_cli(_base(adb) + ["plan", "--run-id", "r1", "--positions", pos, "--market-db", mkt])
        rc, o = _run_cli(_base(adb) + ["execute", "--exec-date", EXEC_D, "--positions", pos,
                                       "--market-db", mkt, "--plan", "",
                                       "--limit-rules", _rules_file(tmp)])
        assert rc == 1 and "ops_input_invalid" in o["error"], (rc, o)
        rows = st.conn.execute("SELECT status FROM auth_intent").fetchall()
        assert all(r["status"] == "risk_passed" for r in rows), rows   # 一条都没被动
        st.close()


def test_M14_M15_M12_gate_units():
    """门禁23#14/#15/#12：gate_two 板别支持集 fail-closed；卖出不受整手；规则缺口落
    limit_rule_unavailable 不炸批。"""
    from types import SimpleNamespace
    from ops.risk import gate_one, gate_two, load_risk
    cfg = load_risk(os.path.join(ROOT, "ops", "risk.yaml"))
    pos = {"as_of": "2024-01-12", "capital_cents": 10 ** 12, "hash": "h",
           "positions": [{"market": "sh", "code": "600001", "qty": 150,
                          "buy_date": "2024-01-02", "buy_price": 10.0}]}
    it = SimpleNamespace(market="sh", code="600001", side="sell", qty=150, lot_size=100,
                         order_type="market", limit_price=None, band=(), exec_date=EXEC_D,
                         expire_date="2024-01-16", ref_close=10.0)
    ch, rej = gate_one(it, cfg, pos, {("sh", "600001"): 10.0}, None, 0, "main")
    assert rej is None and ch["R5"] == "pass", (ch, rej)     # 零股卖出必须放行
    it2 = SimpleNamespace(**{**it.__dict__, "side": "buy"})
    ch2, rej2 = gate_one(it2, cfg, pos, {}, None, 0, "main")
    assert rej2 == "invalid_lot" and ch2["R5"] == "fail", (ch2, rej2)
    bar = {"open": 10.0, "amount_cents": 10 ** 12, "prev_close": 10.0}
    ch3, rej3 = gate_two(it, cfg, bar, "star", False, [], True)
    assert rej3 == "board_not_supported", (ch3, rej3)        # R4 禁板不得从闸二漏网
    ch4, rej4 = gate_two(it, cfg, bar, "main", False, [], True)
    assert rej4 == "limit_rule_unavailable", (ch4, rej4)     # 无匹配规则=fail-closed 拒单不炸批


def test_H26_batch_exposure_and_M21_idempotent():
    """门禁26#26：同标的双 combo 第二条必须被累计口径拒；#21 排序 tie-break 后幂等。"""
    with tempfile.TemporaryDirectory() as tmp:
        st, adb, _ = _analytics(tmp, combos=[("c1", "sh", "600001"), ("c2", "sh", "600001")])
        mkt = _market(tmp)
        pos = os.path.join(tmp, "pos.yaml")
        with open(pos, "w", encoding="utf-8") as f:
            f.write("as_of: 2024-01-12\ncapital_cents: 100000000\npositions: []\n")
        bt = os.path.join(tmp, "bt.yaml")
        with open(bt, "w", encoding="utf-8") as f:
            f.write("sizing: {mode: fixed_pct, position_pct: 0.24, max_positions: 5, lot_size: 100}\n"
                    "execution: {fill_price: next_open, max_order_amount_cents: 100000000000, participation_max: 0.9}\n")
        rc, out = _run_cli(_base(adb) + ["plan", "--run-id", "r1", "--positions", pos,
                                         "--market-db", mkt, "--sizing", bt])
        assert rc == 0 and len(out["intents"]) == 1, out
        assert any(x["reason"] == "single_position_cap" for x in out["rejected"]), out
        rc2, out2 = _run_cli(_base(adb) + ["plan", "--run-id", "r1", "--positions", pos,
                                          "--market-db", mkt, "--sizing", bt])
        assert rc2 == 0
        ids1 = {i["intent_id"] for i in out["intents"]}
        ids2 = {i["intent_id"] for i in out2["intents"]}
        assert ids1 == ids2, (ids1, ids2)
        n = st.conn.execute("SELECT COUNT(*) c FROM auth_intent").fetchone()["c"]
        assert n == 2, n   # 通过+拒绝各一行，重跑无重复
        st.close()


def test_M17_transition_requires_actual_status():
    """门禁26#17：stale frm 迁移必须拒——行上实际 status 说了算。"""
    from core.errors import DataError
    with tempfile.TemporaryDirectory() as tmp:
        st, adb, pos = _analytics(tmp)
        mkt = _market(tmp)
        _run_cli(_base(adb) + ["plan", "--run-id", "r1", "--positions", pos, "--market-db", mkt])
        iid = st.conn.execute("SELECT intent_id FROM auth_intent WHERE status='risk_passed'").fetchone()["intent_id"]
        try:
            ops_cli.A.intent_transition(st.conn, iid, "waiting_confirm", "confirmed",
                                        lambda: "2024-01-15T10:00:00")
            assert False, "stale frm 应拒"
        except DataError as e:
            assert "invalid_state_transition" in str(e), e
        row = st.conn.execute("SELECT status FROM auth_intent WHERE intent_id=?", (iid,)).fetchone()
        assert row["status"] == "risk_passed", dict(row)
        st.close()


def test_M20_sell_derisk_on_overcap_holding():
    """门禁26#20：超限持仓的递减卖出放行；同额买入仍拒。"""
    from types import SimpleNamespace
    from ops.risk import gate_one, load_risk
    cfg = load_risk(os.path.join(ROOT, "ops", "risk.yaml"))
    pos = {"as_of": "2024-01-12", "capital_cents": 10 ** 9, "hash": "h",
           "positions": [{"market": "sh", "code": "600001", "qty": 300000,
                          "buy_date": "2024-01-02", "buy_price": 10.0}]}
    lc = {("sh", "600001"): 10.0}
    base = dict(market="sh", code="600001", qty=50000, lot_size=100, order_type="market",
                limit_price=None, band=(), exec_date=EXEC_D, expire_date="2024-01-16",
                ref_close=10.0)
    ch, rej = gate_one(SimpleNamespace(side="sell", **base), cfg, pos, lc, None, 0, "main")
    assert rej is None and ch["R1"] == "pass", (ch, rej)     # 30%→25% 递减放行
    ch2, rej2 = gate_one(SimpleNamespace(side="buy", **base), cfg, pos, lc, None, 0, "main")
    assert rej2 == "single_position_cap", (ch2, rej2)


def test_M24_rule_gap_env_transparent_chain():
    """门禁26#24：limit_rule_unavailable 归环境类——不打断也不计数 risk2 连续链。"""
    from ops.risk import GATE2_ENV_REASONS
    assert "limit_rule_unavailable" in GATE2_ENV_REASONS
    with tempfile.TemporaryDirectory() as tmp:
        st, adb, pos = _analytics(tmp, run=False)
        seq = 0
        for reason in ("price_deviation", "limit_rule_unavailable", "price_deviation"):
            seq += 1
            st.conn.execute(
                "INSERT INTO auth_intent (intent_id, run_id, grant_id, market, code, side, qty, "
                "order_type, signal_date, exec_date, expire_date, status, reject_reason, created_at, "
                "risk1_json, expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (f"i{seq}", "r0", "g1", "sh", "600001", "buy", 100, "market",
                 SIG_D, EXEC_D, "2024-01-16", "rejected", reason, "2024-01-15T09:00:00",
                 "{}", "2024-01-16T15:00:00"))
        st.conn.commit()
        assert ops_cli.A.risk2_streak(st.conn, "g1", EXEC_D) == 2   # 修复前：break → 1
        st.close()


def test_M25_L4_L5_M23_input_guards():
    """门禁26#25/#4/#5/#23：grant/exec 日期规范、--plan 数组、sizing 值域。"""
    with tempfile.TemporaryDirectory() as tmp:
        st, adb, pos = _analytics(tmp)
        mkt = _market(tmp)
        rc, o = _run_cli(_base(adb) + ["grant", "--grant-date", "2025-1-5", "--profile", "balanced",
                                       "--single-max-cents", "100", "--gross-max-cents", "100",
                                       "--equity-cents", "10000000000"])
        assert rc == 1 and "grant_date_invalid" in o["error"], (rc, o)
        rc, o = _run_cli(_base(adb) + ["execute", "--exec-date", "20250105", "--positions", pos,
                                       "--market-db", mkt, "--limit-rules", _rules_file(tmp)])
        assert rc == 1 and "exec_date_invalid" in o["error"], (rc, o)
        _run_cli(_base(adb) + ["plan", "--run-id", "r1", "--positions", pos, "--market-db", mkt])
        rc, o = _run_cli(_base(adb) + ["execute", "--exec-date", EXEC_D, "--positions", pos,
                                       "--market-db", mkt, "--plan", "5",
                                       "--limit-rules", _rules_file(tmp)])
        assert rc == 1 and "plan_list_invalid" in o["error"], (rc, o)
        bt = os.path.join(tmp, "bt.yaml")
        src = open(os.path.join(ROOT, "backtest.yaml"), encoding="utf-8").read() \
            .replace("lot_size: 100", "lot_size: 0")
        open(bt, "w", encoding="utf-8").write(src)
        rc, o = _run_cli(_base(adb) + ["plan", "--run-id", "r1", "--positions", pos,
                                       "--market-db", mkt, "--sizing", bt])
        assert rc == 2 and "ops_sizing_invalid" in o["error"], (rc, o)
        st.close()


def test_L6_confirm_business_anchor():
    """门禁26#6：confirm 与 execute 同业务锚点——历史日回放 per_order 确认可用。"""
    with tempfile.TemporaryDirectory() as tmp:
        st, adb, pos = _analytics(tmp)
        mkt = _market(tmp)
        _run_cli(_base(adb) + ["plan", "--run-id", "r1", "--positions", pos, "--market-db", mkt])
        rl = _rules_file(tmp)
        rc, o = _run_cli(_base(adb) + ["execute", "--exec-date", EXEC_D, "--positions", pos,
                                       "--market-db", mkt, "--limit-rules", rl])
        iid = o["rejected"][0]["intent_id"]
        rc, o = _run_cli(_base(adb) + ["confirm", "--intent-id", iid, "--yes"])
        assert rc == 1 and "confirm_window_elapsed" in o["error"], (rc, o)   # 墙钟在 2026
        rc, o = _run_cli(_base(adb) + ["confirm", "--intent-id", iid, "--yes",
                                       "--exec-date", EXEC_D])
        assert rc == 0 and o["status"] == "confirmed", (rc, o)               # 业务锚点内
        st.close()


def test_L13_manual_qty_guard():
    """门禁26#13：manual 卖出 qty≤0 在构造前类型化拒绝（不再撞 qty CHECK 裸逃）。"""
    from core.errors import DataError
    from ops.plan import manual_sell_intent
    with tempfile.TemporaryDirectory() as tmp:
        st, adb, pos = _analytics(tmp)
        from ops.positions import load_positions
        from ops.risk import load_risk
        p = load_positions(pos)
        cfg = load_risk(os.path.join(ROOT, "ops", "risk.yaml"))
        try:
            manual_sell_intent(st.conn, "sh", "600001", 0, EXEC_D, "2024-01-16",
                               p, cfg, None, {}, {}, lambda: "2024-01-15T09:00:00")
            assert False, "qty=0 应拒"
        except DataError as e:
            assert "plan_invalid_qty" in str(e), e
        st.close()


def main():
    import traceback
    tests = sorted((k, v) for k, v in globals().items() if k.startswith("test_") and callable(v))
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except Exception:
            failed += 1
            print(f"FAIL {name}")
            traceback.print_exc()
    print(f"{len(tests) - failed}/{len(tests)} PASS")
    if failed:
        sys.exit(1)
    print("ALL PASS")


if __name__ == "__main__":
    main()
