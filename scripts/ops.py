"""ops CLI（第4单设计 v2.4 §4.8）。stdout 一律单行 JSON；不直接发群、不下真实单。

子命令：plan / grant / confirm / halt / resume / execute。
execute 编排（含 adapter.place 调用点）刻意放在本文件而非 ops/ 包内——
selfcheck S10 规定 ops/ 除 adapters/ 外不得出现 place( 调用。
"""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.analytics import AnalyticsStore  # noqa: E402
from core.context import SqliteMarketReader, system_now  # noqa: E402
from core.errors import DataError, EnvError, QuantError  # noqa: E402
from core.signal import canonical_json  # noqa: E402
from ops import auth as A  # noqa: E402
from ops.plan import build_plan  # noqa: E402   # 门禁 P8：manual_sell_intent 未接线 CLI，不静默导入
from ops.positions import load_positions  # noqa: E402
from ops.risk import GATE2_ENV_REASONS, compute_equity, gate_two, load_risk  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _sizing(path):
    from core.backtest.matching import Sizing
    import yaml
    with open(path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    sz = cfg.get("sizing") or {}
    if not isinstance(sz, dict):
        raise EnvError("ops_sizing_invalid: backtest.yaml.sizing 必须为 mapping")
    # 门禁#5（high）：max_order_amount_cents / participation_max 定义在 execution 段
    # （core/backtest/config.py 同源），原实现从 sizing 段取不到 → 静默吃默认，单笔上限
    # 失效（单子约放大 20 倍）。改从 execution 读；缺失显式 EnvError，不静默兜底。
    ex = cfg.get("execution")
    if not isinstance(ex, dict):
        raise EnvError("ops_sizing_invalid: backtest.yaml.execution 必须为 mapping")
    for k in ("max_order_amount_cents", "participation_max"):
        if ex.get(k) is None:
            raise EnvError(f"ops_sizing_invalid: execution.{k} 必填（不静默猜测）")
    return Sizing(position_pct=float(sz.get("position_pct", 0.2)),
                  max_positions=int(sz.get("max_positions", 5)),
                  lot_size=int(sz.get("lot_size", 100)),
                  max_order_amount_cents=int(ex["max_order_amount_cents"]),
                  participation_max=float(ex["participation_max"]))


def _day_bar(reader, market, code, day):
    rows = reader.bars(market, code, day, day, freq="1d")
    return rows[-1] if rows else None


def cmd_plan(args, store, clock):
    positions = load_positions(args.positions)
    risk_cfg = load_risk(args.risk)
    sizing = _sizing(args.sizing)
    reader = SqliteMarketReader(args.market_db)
    run = store.conn.execute("SELECT data_as_of FROM sig_run WHERE run_id=?", (args.run_id,)).fetchone()
    if run is None:
        raise DataError(f"run_not_found: {args.run_id}")
    rows = store.conn.execute(
        "SELECT DISTINCT date FROM sig_combo WHERE run_id=? AND direction='long'",
        (args.run_id,)).fetchall()
    if not rows:
        raise DataError(f"run_not_found 或该 run 无 long 组合行: run_id={args.run_id}")
    sig_dates = sorted(str(r["date"])[:10] for r in rows)
    cal = reader.trading_days(sig_dates[0], sig_dates[-1])
    cal = [str(c)[:10] for c in cal]
    if not cal or max(sig_dates) not in cal:
        cal = sorted(set(cal + [max(sig_dates)]))
    # 门禁#7（high）：live 常态 data_as_of==信号日，as_of=None 被 reader 封顶取不到次日；
    # 次日规划是向日历问未来（非行情读数），显式传窗口终点 as_of 旁路 data_as_of 封顶。
    ext = reader.trading_days(max(sig_dates), max(sig_dates)[:4] + "-12-31",
                              as_of=max(sig_dates)[:4] + "-12-31")
    for d in ext:
        d = str(d)[:10]
        if d not in cal:
            cal.append(d)
    cal = sorted(cal)
    boards, refs, amounts, closes = {}, {}, {}, {}
    for r in store.conn.execute(
            "SELECT DISTINCT market, code, date FROM sig_combo WHERE run_id=? AND direction='long'",
            (args.run_id,)).fetchall():
        key = (r["market"], r["code"])
        m = reader.meta(*key)
        if m is not None:
            boards[key] = m.get("board") or m["board"] if isinstance(m, dict) else m.board
        b = _day_bar(reader, key[0], key[1], r["date"])
        if b is not None:
            refs[key] = float(b.close if hasattr(b, "close") else b["close"])
            a = b.amount_cents if hasattr(b, "amount_cents") else b["amount_cents"]
            amounts[key] = int(a) if a is not None else 0
            closes[key] = refs[key]
    intents, rejected = build_plan(store.conn, args.run_id, positions, risk_cfg, sizing,
                                   cal, boards, closes, refs, amounts, clock)
    store.conn.commit()
    return {"run_id": args.run_id, "as_of": clock()[:10], "positions_hash": positions["hash"],
            "intents": [dict(i) for i in intents], "rejected": rejected}


def cmd_grant(args, store, clock):
    risk_cfg = load_risk(args.risk)
    if args.profile not in risk_cfg["profiles"]:
        raise DataError(f"grant_profile_unknown: {args.profile!r} 不在 risk.yaml profiles")
    if args.equity_cents is not None:
        equity = int(args.equity_cents)
    else:
        positions = load_positions(args.positions)
        equity = compute_equity(positions, {})
    hard_single = equity * risk_cfg["single_max_pct"]
    hard_gross = equity * risk_cfg["gross_max_pct"]
    if args.single_max_cents > hard_single or args.gross_max_cents > hard_gross:
        raise DataError(f"grant_wider_than_risk: 授权上限 ({args.single_max_cents},{args.gross_max_cents}) "
                        f"宽于风控硬上限 ({hard_single:.0f},{hard_gross:.0f})（R8/A-19）")
    gid = A.create_grant(store.conn, args.grant_date, args.profile, args.single_max_cents,
                         args.gross_max_cents, clock, args.expires_at)
    store.conn.commit()
    return {"grant_id": gid, "status": "ACTIVE", "equity_cents": equity}


def cmd_confirm(args, store, clock):
    row = store.conn.execute("SELECT intent_id, run_id, grant_id, market, code, side, qty, order_type, limit_price, signal_date, exec_date, expire_date, status, reject_reason, risk1_json, risk2_json, created_at, confirmed_at, expires_at, executed_at FROM auth_intent WHERE intent_id=?", (args.intent_id,)).fetchone()
    if row is None:
        raise DataError(f"intent_not_found: {args.intent_id}")
    # 门禁 P30：确认必须仍在窗口内——超时只能由执行侧置 expired，CLI 不得放行迟到确认（A-18）
    if str(row["expires_at"])[:19] < clock()[:19]:
        raise DataError(f"confirm_window_elapsed: intent {args.intent_id} 确认窗已过")
    if not args.yes:
        return {"confirm_dry": {"intent_id": args.intent_id, "status": row["status"],
                                "market": row["market"], "code": row["code"],
                                "side": row["side"], "qty": row["qty"]}}
    if row["status"] != "waiting_confirm":
        raise DataError(f"invalid_state_transition: auth_intent {args.intent_id} {row['status']}→confirmed")
    A.intent_transition(store.conn, args.intent_id, "waiting_confirm", "confirmed", clock)
    store.conn.commit()
    return {"intent_id": args.intent_id, "status": "confirmed"}


def cmd_halt(args, store, clock):
    risk_cfg = load_risk(args.risk)
    A.halt(store.conn, args.grant_id, clock, reason=args.reason,
           cooldown_min=int(risk_cfg["cooldown_min"]))
    store.conn.commit()
    return {"grant_id": args.grant_id, "status": "HALTED", "reason": args.reason}


def cmd_resume(args, store, clock):
    gid = A.resume(store.conn, args.grant_id, clock, yes=bool(args.yes))
    store.conn.commit()
    return {"from_grant": args.grant_id, "new_grant_id": gid, "status": "ACTIVE"}


def cmd_execute(args, store, clock):
    from ops.adapters.dry_run import DryRunAdapter
    if args.adapter != "dry_run":
        raise DataError(f"adapter_unavailable: 首版仅 dry_run，got {args.adapter!r}")
    positions = load_positions(args.positions)
    risk_cfg = load_risk(args.risk)
    reader = SqliteMarketReader(args.market_db)
    rules = _rules(args.market_db, getattr(args, "limit_rules", None))
    adapter = DryRunAdapter(store.conn)
    now = clock()
    day = args.exec_date or now[:10]
    # 人工闸计时基准：显式 --exec-date 时以该业务日终为界（执行日是显式业务日期，
    # 不让墙钟与历史/夹具日期打架）；缺省退回实时钟。
    ref_now = (args.exec_date + "T15:00:00") if args.exec_date else now   # 日内业务基准（非日终，确认窗不跨零点）
    violation = A.apply_integrity_halt(store.conn, day, lambda: ref_now,
                                       cooldown_min=int(risk_cfg["cooldown_min"]))
    grant = A.active_grant(store.conn, day, ref_now)
    halted = bool(violation)
    out_exec, out_rej = [], []
    ids = json.loads(args.plan) if args.plan else None
    rows = store.conn.execute(
        "SELECT intent_id, run_id, grant_id, market, code, side, qty, order_type, limit_price, signal_date, exec_date, expire_date, status, reject_reason, risk1_json, risk2_json, created_at, confirmed_at, expires_at, executed_at FROM auth_intent WHERE exec_date=? AND status IN ('risk_passed','waiting_confirm','confirmed') "
        "ORDER BY rowid", (day,)).fetchall()
    if ids is not None:   # 门禁 N5：显式空 plan = 处理 0 条，不是全量
        want = set(ids)
        rows = [r for r in rows if r["intent_id"] in want]
    for r in rows:
        st = r["status"]
        # 门禁 P5：execute 的 positions 不再是死读取——意图 risk1.positions_hash
        # 与当前快照不一致 = 持仓已变，旧意图作废拒绝（stale_positions），防按过期仓位下单
        try:
            r1 = json.loads(r["risk1_json"])
        except (TypeError, ValueError):
            r1 = {}
        if r1.get("positions_hash") and r1["positions_hash"] != positions["hash"]:
            A.intent_transition(store.conn, r["intent_id"], st, "rejected", lambda: ref_now,
                                "stale_positions")
            out_rej.append({"intent_id": r["intent_id"], "reason": "stale_positions"})
            continue
        if halted:
            A.intent_transition(store.conn, r["intent_id"], st, "rejected", lambda: ref_now,
                                "exec_integrity_violation")
            out_rej.append({"intent_id": r["intent_id"], "reason": "exec_integrity_violation"})
            continue
        # 人工闸判定实时取授权（循环内熔断即时生效，不留用循环前的旧 grant）
        lg = A.active_grant(store.conn, day, ref_now)
        if lg is None:
            # 门禁 H2：区分「无授权」与「授权已 HALTED」——后者剩余 pending 意图一律
            # rejected(circuit_breaker_halted) 并补记 grant_id，不得降级回 per_order 排队
            halted_g = store.conn.execute(
                "SELECT grant_id FROM auth_grant WHERE grant_date=? AND status='HALTED' "
                "ORDER BY grant_id DESC LIMIT 1", (day,)).fetchone()
            if halted_g is not None:
                store.conn.execute("UPDATE auth_intent SET grant_id=? WHERE intent_id=?",
                                   (halted_g["grant_id"], r["intent_id"]))
                A.intent_transition(store.conn, r["intent_id"], st, "rejected", lambda: ref_now,
                                    "circuit_breaker_halted")
                out_rej.append({"intent_id": r["intent_id"], "reason": "circuit_breaker_halted"})
                continue
            # per_order 默认档：risk_passed → waiting_confirm（expires=created+window）
            if st == "risk_passed":
                A.intent_transition(store.conn, r["intent_id"], "risk_passed", "waiting_confirm", lambda: ref_now)
                # 门禁#8（high）：窗口锚在「进入 waiting_confirm 的时刻」(ref_now)——
                # created_at 是 plan 时刻，执行日首跑即已过期，per_order 永远被 sweep 判死。
                store.conn.execute("UPDATE auth_intent SET expires_at=? WHERE intent_id=?",
                                   (_plus(ref_now, risk_cfg["confirm_window_s"]), r["intent_id"]))
                st = "waiting_confirm"
            if st == "waiting_confirm":
                if _expired(store.conn, r["intent_id"], ref_now):
                    continue  # 超时者由末尾 sweep 统一置 expired（A-18），本轮不处理
                out_rej.append({"intent_id": r["intent_id"], "reason": "waiting_confirm"})
                continue
        elif st == "waiting_confirm" and lg is not None:
            # 门禁 N26：早前 per_order 遗留的 waiting_confirm，本轮已有 ACTIVE 授权——
            # waiting_confirm→confirmed 放行，不再滞留死区
            A.intent_transition(store.conn, r["intent_id"], "waiting_confirm", "confirmed",
                                lambda: ref_now, "daily_grant")
            store.conn.execute("UPDATE auth_intent SET grant_id=? WHERE intent_id=?",
                               (lg["grant_id"], r["intent_id"]))
            st = "confirmed"
        elif st == "risk_passed":
            # daily_grant 放行过人工闸：走完整迁移链 risk_passed→waiting_confirm→confirmed
            # （06 §6.1 人工闸解除=授权覆盖，状态机不留跳跃边）
            A.intent_transition(store.conn, r["intent_id"], "risk_passed", "waiting_confirm", lambda: ref_now,
                                "daily_grant")
            A.intent_transition(store.conn, r["intent_id"], "waiting_confirm", "confirmed", lambda: ref_now,
                                "daily_grant")
            store.conn.execute("UPDATE auth_intent SET grant_id=? WHERE intent_id=?",
                               (lg["grant_id"], r["intent_id"]))
            st = "confirmed"
        if st != "confirmed":
            continue
        key = (r["market"], r["code"])
        m = reader.meta(*key)
        board = (m.get("board") if isinstance(m, dict) else m.board) if m else None
        is_st = bool(m.get("is_st") if isinstance(m, dict) else m.is_st) if m else False
        prev = _day_bar(reader, key[0], key[1], r["signal_date"])
        exbar = _day_bar(reader, key[0], key[1], r["exec_date"])
        exec_bar = None
        if exbar is not None:
            d = exbar if not hasattr(exbar, "keys") else dict(exbar)
            g = (lambda o, k: getattr(o, k) if hasattr(o, k) else o[k])
            exec_bar = {"open": float(g(d, "open")), "amount_cents": int(g(d, "amount_cents") or 0),
                        "prev_close": float(g(prev, "close")) if prev is not None else None}
        class _I:
            pass
        it = _I()
        it.qty, it.side, it.exec_date, it.ref_close = int(r["qty"]), r["side"], r["exec_date"], \
            json.loads(r["risk1_json"])["ref_close"]
        # R13：意图关联过授权且该授权已非 ACTIVE（熔断中）→ circuit_breaker_halted；
        # per_order 通道（无 grant）R13 恒过（人工确认本身即放行，§4.6/§5.2）。
        g_ok = True
        if r["grant_id"]:
            g_row = store.conn.execute("SELECT status FROM auth_grant WHERE grant_id=?",
                                       (r["grant_id"],)).fetchone()
            g_ok = g_row is None or g_row["status"] == "ACTIVE"
        checks, rej = gate_two(it, risk_cfg, exec_bar, board, is_st, rules, g_ok)
        store.conn.execute("UPDATE auth_intent SET risk2_json=? WHERE intent_id=?",
                           (canonical_json(checks), r["intent_id"]))
        if rej:
            A.intent_transition(store.conn, r["intent_id"], "confirmed", "rejected", lambda: ref_now, rej)
            if rej not in GATE2_ENV_REASONS:   # 门禁 N10：集合单一来源
                A.maybe_break_risk2(store.conn, r["grant_id"] or (grant or {}).get("grant_id"),
                                day, risk_cfg, lambda: ref_now)
            out_rej.append({"intent_id": r["intent_id"], "reason": rej})
            continue
        try:
            ack = adapter.place(dict(r), lambda: ref_now)   # 门禁 N32：回放日审计 ts 用业务基准
        except Exception as e:  # 适配器异常 → abort_mismatch + rejected，绝不重试（§8）
            store.conn.execute(
                "INSERT INTO exec_audit (intent_id, adapter, action, detail_json, ts) VALUES (?,?,?,?,?)",
                (r["intent_id"], adapter.name, "abort_mismatch",
                 canonical_json({"error": str(e)}), ref_now))  # 门禁#6：回放日归属用业务基准
            A.intent_transition(store.conn, r["intent_id"], "confirmed", "rejected", lambda: ref_now,
                                "adapter_error")
            out_rej.append({"intent_id": r["intent_id"], "reason": "adapter_error"})
            continue
        A.intent_transition(store.conn, r["intent_id"], "confirmed", "executed", lambda: ref_now)
        out_exec.append({"intent_id": r["intent_id"], "ack": ack.raw})
        A.check_grant_breach(store.conn, A.active_grant(store.conn, day, ref_now), day,
                             lambda: ref_now, cooldown_min=int(risk_cfg["cooldown_min"]))
    # 门禁 P31：超时清扫走 intent_transition 逐行迁移——raw UPDATE 绕过状态机校验
    # 且不写 audit_log，违反「状态迁移全部留痕」（ops/auth 文档不变量）。
    stale = store.conn.execute(
        "SELECT intent_id FROM auth_intent WHERE status='waiting_confirm' "
        "AND expires_at < ?", (ref_now,)).fetchall()
    for sr in stale:
        A.intent_transition(store.conn, sr["intent_id"], "waiting_confirm", "expired",
                            lambda: ref_now, "confirm_timeout")
    store.conn.commit()
    return {"executed": out_exec, "rejected": out_rej, "halted": halted}


def _rules(market_db, explicit=None):
    """与 scripts/backtest.py _probe_limit_rules 同法（run.py §9）：显式优先，
    否则从 market.db 逐级向上找含 migrations/ 的仓库根下的 rules/limit_rules.yaml。
    返回规则列表（resolve_limit_pct 入参形态）。"""
    from core.limit_rules import load_limit_rules
    if explicit:
        if not os.path.isfile(explicit):
            raise EnvError(f"limit_rules 缺失: {explicit}")
        path = explicit
    else:
        d = os.path.dirname(os.path.abspath(market_db))
        path = None
        while True:
            cand = os.path.join(d, "rules", "limit_rules.yaml")
            if os.path.isdir(os.path.join(d, "migrations")):
                path = cand
                break
            parent = os.path.dirname(d)
            if parent == d:
                break
            d = parent
        if path is None or not os.path.isfile(path):
            raise EnvError(f"limit_rules.yaml 缺失或不可读: {path}")
    data = load_limit_rules(path)
    return data["rules"]


def _plus(iso, seconds):
    from datetime import datetime, timedelta
    return (datetime.fromisoformat(str(iso)) + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def _expired(conn, intent_id, now):   # 门禁 N6：window_s 死参删
    # 门禁#8：判据改为进入 waiting_confirm 时写入的 expires_at（锚点见 cmd_execute）
    row = conn.execute("SELECT expires_at FROM auth_intent WHERE intent_id=?", (intent_id,)).fetchone()
    return str(row["expires_at"])[:19] < str(now)[:19]


def main(argv=None):
    ap = argparse.ArgumentParser(prog="ops.py")
    ap.add_argument("--analytics-db", required=True)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("plan")
    p.add_argument("--run-id", required=True)
    p.add_argument("--positions", required=True)
    p.add_argument("--risk", default=os.path.join(REPO, "ops", "risk.yaml"))
    p.add_argument("--sizing", default=os.path.join(REPO, "backtest.yaml"))
    p.add_argument("--market-db", required=True)

    g = sub.add_parser("grant")
    g.add_argument("--grant-date", required=True)
    g.add_argument("--profile", required=True)
    g.add_argument("--single-max-cents", type=int, required=True)
    g.add_argument("--gross-max-cents", type=int, required=True)
    g.add_argument("--expires-at")
    g.add_argument("--equity-cents", type=int)
    g.add_argument("--positions", default=os.path.join(REPO, "ops", "positions.yaml"))
    g.add_argument("--risk", default=os.path.join(REPO, "ops", "risk.yaml"))

    c = sub.add_parser("confirm")
    c.add_argument("--intent-id", required=True)
    c.add_argument("--yes", action="store_true")

    h = sub.add_parser("halt")
    h.add_argument("--grant-id", required=True)
    h.add_argument("--reason", default="manual")
    h.add_argument("--risk", default=os.path.join(REPO, "ops", "risk.yaml"))

    r = sub.add_parser("resume")
    r.add_argument("--grant-id", required=True)
    r.add_argument("--yes", action="store_true")

    e = sub.add_parser("execute")
    e.add_argument("--exec-date")
    e.add_argument("--plan")
    e.add_argument("--adapter", default="dry_run")
    e.add_argument("--positions", required=True)
    e.add_argument("--risk", default=os.path.join(REPO, "ops", "risk.yaml"))
    e.add_argument("--market-db", required=True)
    e.add_argument("--limit-rules", default=None)

    args = ap.parse_args(argv)
    store = AnalyticsStore(args.analytics_db)
    clock = system_now
    try:
        fn = {"plan": cmd_plan, "grant": cmd_grant, "confirm": cmd_confirm,
              "halt": cmd_halt, "resume": cmd_resume, "execute": cmd_execute}[args.cmd]
        out = fn(args, store, clock)
        print(json.dumps(out, ensure_ascii=False, default=str))
        return 0
    except QuantError as ex:
        print(json.dumps({"error": str(ex), "kind": type(ex).__name__}, ensure_ascii=False))
        return ex.code
    finally:
        store.close()


if __name__ == "__main__":
    sys.exit(main())
