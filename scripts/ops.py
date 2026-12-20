"""ops CLI（第4单设计 v2.4 §4.8）。stdout 一律单行 JSON；不直接发群、不下真实单。

子命令：plan / grant / confirm / halt / resume / execute。
execute 编排（含 adapter.place 调用点）刻意放在本文件而非 ops/ 包内——
selfcheck S10 规定 ops/ 除 adapters/ 外不得出现 place( 调用。
"""

import argparse
import json
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.analytics import AnalyticsStore  # noqa: E402
from core.context import SqliteMarketReader, system_now  # noqa: E402
from core.errors import DataError, EnvError, QuantError  # noqa: E402
from core.signal import canonical_json  # noqa: E402
from ops import auth as A  # noqa: E402
from ops.plan import AI_COLS, build_plan  # noqa: E402   # 门禁 P8：manual_sell_intent 未接线 CLI，不静默导入
from ops.positions import load_positions  # noqa: E402
from ops.risk import GATE2_ENV_REASONS, compute_equity, gate_two, load_risk  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _sizing(path):
    from core.backtest.matching import Sizing
    import yaml
    # 门禁26#7/#23：与 load_risk/load_positions 同规——解析类失败落 EnvError、值域
    # 非法落 ops_sizing_invalid，不再 yaml.YAMLError/AttributeError/ZeroDivisionError
    # 裸逃（单行 JSON 契约 + lot_size=0 除零 / 负数反向取整超预算）。
    try:
        with open(path, encoding="utf-8") as f:
            cfg = yaml.safe_load(f)
    except OSError as e:
        raise EnvError(f"ops_sizing_invalid: {path} 不可读: {e}") from e
    except yaml.YAMLError as e:
        raise EnvError(f"ops_sizing_invalid: {path} 解析失败: {e}") from e
    if not isinstance(cfg, dict):
        raise EnvError(f"ops_sizing_invalid: {path} 顶层必须为 mapping")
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
    out = Sizing(position_pct=float(sz.get("position_pct", 0.2)),
                 max_positions=int(sz.get("max_positions", 5)),
                 lot_size=int(sz.get("lot_size", 100)),
                 max_order_amount_cents=int(ex["max_order_amount_cents"]),
                 participation_max=float(ex["participation_max"]))
    bad = [k for k, ok in (("position_pct", 0 < out.position_pct <= 1),
                           ("max_positions", out.max_positions > 0),
                           ("lot_size", out.lot_size > 0),
                           ("max_order_amount_cents", out.max_order_amount_cents > 0),
                           ("participation_max", 0 < out.participation_max <= 1)) if not ok]
    if bad:
        raise EnvError(f"ops_sizing_invalid: 值域非法 {bad}（对齐 load_backtest_config 口径）")
    return out


def _prev_bar_of(reader, market, code, day):
    """严格早于 day 的最后一根日线（回看 30 日，覆盖长假/停牌边界）。"""
    import datetime as _dtm
    d1 = (_dtm.date.fromisoformat(str(day)[:10]) - _dtm.timedelta(days=1)).isoformat()
    rows = reader.bars(market, code, (_dtm.date.fromisoformat(str(day)[:10])
                                      - _dtm.timedelta(days=30)).isoformat(), d1, freq="1d")
    return rows[-1] if rows else None


def _day_bar(reader, market, code, day):
    rows = reader.bars(market, code, day, day, freq="1d")
    return rows[-1] if rows else None


def cmd_plan(args, store, clock):
    positions = load_positions(args.positions)
    risk_cfg = load_risk(args.risk)
    sizing = _sizing(args.sizing)
    # 门禁23#16（medium，M16）：plan 的 order_qty 用 backtest.yaml 参与率、闸二 R11 用
    # risk.yaml——两处不一致时 plan 出的 risk_passed 会在执行被 participation_cap 拒
    # 并推 risk2 连击。plan 侧以 R11 为上限钳制（宁可保守，不放行必拒单）。
    import dataclasses
    sizing = dataclasses.replace(
        sizing, participation_max=min(sizing.participation_max, risk_cfg["participation_max"]))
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
    # 门禁21#16(M16)：窗口截到信号当年 12-31，年末最后交易日次日落在日历里
    # 取不到 → 全部 not_trading_day。延到次年 1-31 覆盖跨年首交易日。
    _ny = str(int(max(sig_dates)[:4]) + 1) + "-01-31"
    ext = reader.trading_days(max(sig_dates), _ny, as_of=_ny)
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
    # 门禁21#10(M10)：last_closes 此前只从信号行构建，非信号持仓在 R1/R2 里
    # 按成本近似市值可掩盖越限——为全部持仓代码回看补收盘，缺则拒。
    for p in positions["positions"]:
        k = (p["market"], p["code"])
        if k in closes:
            continue
        b = None
        import datetime as _dtm
        for back in range(15):
            d = (_dtm.date.fromisoformat(sig_dates[-1]) - _dtm.timedelta(days=back)).isoformat()
            b = _day_bar(reader, k[0], k[1], d)
            if b is not None:
                break
        if b is None:
            raise DataError(f"plan_no_last_close: 持仓 {k} 近15日无收盘，R1/R2 估值不可信")
        closes[k] = float(b.close if hasattr(b, "close") else b["close"])
    # 门禁21#11(M11)：plan 也要过 R8——载入次日 ACTIVE 授权传给 gate_one
    _nd = next((d for d in cal if d > sig_dates[-1]), None)
    # 用执行日业务锚点而非 wall clock（与 cmd_execute 的 ref_now 同机制），
    # 否则日历外/历史日期规划会把有效授权懒判过期
    plan_grant = A.active_grant(store.conn, _nd, _nd + "T00:00:00") if _nd else None
    intents, rejected = build_plan(store.conn, args.run_id, positions, risk_cfg, sizing,
                                   cal, boards, closes, refs, amounts, clock, grant=plan_grant)
    store.conn.commit()
    return {"run_id": args.run_id, "as_of": clock()[:10], "positions_hash": positions["hash"],
            "intents": [dict(i) for i in intents], "rejected": rejected}


def _position_closes(market_db, positions, grant_date):
    """持仓代码 → 最近可用收盘（≤grant_date 回看 15 日）。缺收盘 = 授权估值不可信，拒。"""
    reader = SqliteMarketReader(market_db)
    closes = {}
    for p in positions["positions"]:
        b = None
        import datetime as _dtm
        for back in range(15):
            d = (_dtm.date.fromisoformat(grant_date[:10]) - _dtm.timedelta(days=back)).isoformat()
            b = _day_bar(reader, p["market"], p["code"], d)
            if b is not None:
                break
        if b is None:
            raise DataError(f"grant_no_last_close: {p['market']}.{p['code']} 近15日无收盘，无法市值估值")
        closes[(p["market"], p["code"])] = float(b.close if hasattr(b, "close") else b["close"])
    return closes


def cmd_grant(args, store, clock):
    risk_cfg = load_risk(args.risk)
    # 门禁26#25（medium，M25）：grant_date 原样入库进 grant_id 与 expires_at 拼接，
    # 非规范串（2025-1-5/20250606）字典序不可预测且 active_grant 永不命中——静默无效授权。
    _require_iso_day(args.grant_date, "grant_date")
    if args.profile not in risk_cfg["profiles"]:
        raise DataError(f"grant_profile_unknown: {args.profile!r} 不在 risk.yaml profiles")
    # 门禁21#6(L6)：负上限会过 R8 比较但落 CHECK/语义错乱，显式拒
    if args.single_max_cents < 0 or args.gross_max_cents < 0:
        raise DataError("grant_limit_negative: single/gross 上限不得为负")
    # 门禁21#17(M17)：--expires-at 未校验即入库，纯日期串按字典序恒小于当日时间戳
    # → 首读即被惰性判 EXPIRED 静默掉 per_order；乱串则永不过期。归一并拒非法。
    exp = args.expires_at
    if exp is not None:
        import re as _re
        if _re.fullmatch(r"\d{4}-\d{2}-\d{2}", exp):
            exp = exp + "T23:59:59"
        try:
            import datetime as _d
            _d.datetime.fromisoformat(str(exp)[:19])
        except ValueError:
            raise DataError(f"grant_expires_invalid: {args.expires_at!r} 非 ISO 时间/日期")
    # 门禁21#19（high）：成本估值会放大浮亏组合的权益、架空 R8/A-19 硬上限——
    # 有持仓必须市场估值；给了 --equity-cents 且有行情时也做交叉核验（±5%）
    # 门禁23#21（medium，M21）：--equity-cents 且缺 --market-db 时此前完全不加载持仓、
    # 任意权益值直通——与自动计算路径的 grant_needs_market 自相矛盾。统一：
    # 有持仓必须有行情估值，--equity-cents 只是声明值，偏差>5% 仍拒。
    positions = load_positions(args.positions)
    if positions["positions"] and not args.market_db:
        raise DataError("grant_needs_market: 有持仓时权益必须按市值估（--market-db 必填，成本估值会放大浮亏）")
    market_equity = compute_equity(
        positions, _position_closes(args.market_db, positions, args.grant_date)
        if positions["positions"] else {})
    if args.equity_cents is not None:
        equity = int(args.equity_cents)
        # 交叉核验限定有持仓场景：空仓时 capital_cents 是模板值、--equity-cents 是
        # 人工账户声明，两者语义不同层级，不强判（越权路径已由 grant_needs_market 封死）
        if positions["positions"] and market_equity and abs(equity - market_equity) > market_equity * 0.05:
            raise DataError(f"grant_equity_mismatch: --equity-cents {equity} 与市场估值 {market_equity} 偏差>5%")
    else:
        equity = market_equity
    hard_single = equity * risk_cfg["single_max_pct"]
    hard_gross = equity * risk_cfg["gross_max_pct"]
    if args.single_max_cents > hard_single or args.gross_max_cents > hard_gross:
        raise DataError(f"grant_wider_than_risk: 授权上限 ({args.single_max_cents},{args.gross_max_cents}) "
                        f"宽于风控硬上限 ({hard_single:.0f},{hard_gross:.0f})（R8/A-19）")
    gid = A.create_grant(store.conn, args.grant_date, args.profile, args.single_max_cents,
                         args.gross_max_cents, clock, exp)
    store.conn.commit()
    return {"grant_id": gid, "status": "ACTIVE", "equity_cents": equity}


def cmd_confirm(args, store, clock):
    row = store.conn.execute(f"SELECT {AI_COLS} FROM auth_intent WHERE intent_id=?",
                               (args.intent_id,)).fetchone()
    if row is None:
        raise DataError(f"intent_not_found: {args.intent_id}")
    # 门禁 P30：确认必须仍在窗口内——超时只能由执行侧置 expired，CLI 不得放行迟到确认（A-18）
    # 门禁26#6（low，L6）：execute 把窗口锚在业务日（ref_now），confirm 却拿墙钟比对
    # ——历史/回放 --exec-date 场景 confirm 永远 elapsed。同锚点：--exec-date 传入即用。
    anchor = clock()
    if getattr(args, "exec_date", None):
        anchor = _require_iso_day(args.exec_date, "exec_date") + "T15:00:00"
    if str(row["expires_at"])[:19] < str(anchor)[:19]:
        raise DataError(f"confirm_window_elapsed: intent {args.intent_id} 确认窗已过")
    if not args.yes:
        return {"confirm_dry": {"intent_id": args.intent_id, "status": row["status"],
                                "market": row["market"], "code": row["code"],
                                "side": row["side"], "qty": row["qty"]}}
    if row["status"] != "waiting_confirm":
        raise DataError(f"invalid_state_transition: auth_intent {args.intent_id} {row['status']}→confirmed")
    A.intent_transition(store.conn, args.intent_id, "waiting_confirm", "confirmed",
                        lambda: anchor)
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


def _require_iso_day(v, what):
    """CLI 业务日期参数统一守卫：非规范串此前静默匹配 0 行/污染字典序比较。"""
    from core.signal import is_valid_date
    if not is_valid_date(str(v)):
        raise DataError(f"{what}_invalid: {v!r} 必须为 YYYY-MM-DD")
    return str(v)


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
    day = _require_iso_day(args.exec_date, "exec_date") if args.exec_date else now[:10]
    # 人工闸计时基准：显式 --exec-date 时以该业务日终为界（执行日是显式业务日期，
    # 不让墙钟与历史/夹具日期打架）；缺省退回实时钟。
    ref_now = (args.exec_date + "T15:00:00") if args.exec_date else now   # 日内业务基准（非日终，确认窗不跨零点）
    violation = A.apply_integrity_halt(store.conn, day, lambda: ref_now,
                                       cooldown_min=int(risk_cfg["cooldown_min"]))
    grant = A.active_grant(store.conn, day, ref_now)
    halted = bool(violation)
    out_exec, out_rej = [], []
    # 门禁23#9（low，L9）：`--plan ""`（shell 变量未设的常态）此前落 None=全量执行，
    # 违背 N5「显式空 plan=0 条」——显式给出就走解析（空串→input_invalid(1)）。
    ids = json.loads(args.plan) if args.plan is not None else None
    if ids is not None and (not isinstance(ids, list)
                            or not all(isinstance(x, str) for x in ids)):
        # 门禁26#5（low，L5）：--plan 5/true/'"abc"' 此前 TypeError 炸 traceback 或
        # 静默匹配 0 行——契约：字符串数组，否则 DataError(1)。
        raise DataError(f"plan_list_invalid: --plan 必须为 intent_id 字符串数组，got {ids!r}")
    rows = store.conn.execute(
        f"SELECT {AI_COLS} FROM auth_intent WHERE exec_date=? "
        "AND status IN ('risk_passed','waiting_confirm','confirmed') "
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
            # waiting_confirm→confirmed 放行，不再滞留死区。
            # 门禁23#22（high）：借授权转正前必须过窗口——per_order 确认窗已过的行
            # 只能 expired（A-18），绝不 confirmed，否则过期单送适配器。
            if _expired(store.conn, r["intent_id"], ref_now):
                continue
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
        if st == "confirmed" and lg is not None and not r["grant_id"]:
            # 门禁21#14(M14)：per_order 已确认后再遇 ACTIVE 授权执行，行上 grant_id
            # 为空 → check_grant_breach 的 gross 合计与 R13 都漏算这笔。补挂。
            store.conn.execute("UPDATE auth_intent SET grant_id=? WHERE intent_id=?",
                               (lg["grant_id"], r["intent_id"]))
        if st != "confirmed":
            continue
        key = (r["market"], r["code"])
        m = reader.meta(*key)
        board = (m.get("board") if isinstance(m, dict) else m.board) if m else None
        is_st = bool(m.get("is_st") if isinstance(m, dict) else m.is_st) if m else False
        # 门禁23#17（medium，M17）：manual sell 的 signal_date==exec_date，按 signal_date
        # 取 prev 会拿到执行日自身收盘（look-ahead，R9/R10 带算错）。prev 一律取严格
        # 早于执行日的最后一根（plan 路径 signal_date 本就是前一交易日，结果不变）。
        prev = _prev_bar_of(reader, key[0], key[1], r["exec_date"])
        exbar = _day_bar(reader, key[0], key[1], r["exec_date"])
        exec_bar = None
        if exbar is not None:
            d = exbar if not hasattr(exbar, "keys") else dict(exbar)
            g = (lambda o, k: getattr(o, k) if hasattr(o, k) else o[k])
            _o, _a = g(d, "open"), g(d, "amount_cents")
            _pc = g(prev, "close") if prev is not None else None
            # 门禁21#12(M12)：NULL open/close 不得 float() 炸整批、NULL amount 不得
            # 强转 0 落 participation_cap——字段缺=环境类 exec_data_unavailable。
            if _o is not None and _a is not None and _pc is not None:
                exec_bar = {"open": float(_o), "amount_cents": int(_a), "prev_close": float(_pc)}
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
            # 门禁21#5(L5)：悬空 grant_id 在风控闸上必须 fail-closed
            g_ok = g_row is not None and g_row["status"] == "ACTIVE"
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
            # 门禁23#23（high）：abort_mismatch 按 §8 就是熔断信号——本批立即拉闸：
            # ACTIVE 授权 HALT(exec_integrity)，halted 置真使剩余意图走熔断通道，
            # 不再有任何一单送适配器（此前 halted 只在循环前算一次，异常后继续放行）。
            if grant is not None:
                A.halt(store.conn, grant["grant_id"], lambda: ref_now, reason="exec_integrity",
                       cooldown_min=int(risk_cfg["cooldown_min"]))
                grant = None
            halted = True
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
    g.add_argument("--market-db", default=None)
    g.add_argument("--equity-cents", type=int)
    g.add_argument("--positions", default=os.path.join(REPO, "ops", "positions.yaml"))
    g.add_argument("--risk", default=os.path.join(REPO, "ops", "risk.yaml"))

    c = sub.add_parser("confirm")
    c.add_argument("--intent-id", required=True)
    c.add_argument("--exec-date", default=None)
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
    store = None
    clock = system_now
    try:
        # 门禁23#18（medium，M18）：构造失败（缺库/迁移错→EnvError）此前逃在 try 外，
        # traceback 直出、无 JSON、无退出码分型。
        store = AnalyticsStore(args.analytics_db)
        fn = {"plan": cmd_plan, "grant": cmd_grant, "confirm": cmd_confirm,
              "halt": cmd_halt, "resume": cmd_resume, "execute": cmd_execute}[args.cmd]
        out = fn(args, store, clock)
        print(json.dumps(out, ensure_ascii=False, default=str))
        return 0
    except QuantError as ex:
        print(json.dumps({"error": str(ex), "kind": type(ex).__name__}, ensure_ascii=False))
        return ex.code
    except (json.JSONDecodeError, ValueError) as ex:
        # 门禁21#6(L6)：用户输入类错误也须保持单行 JSON 契约（数据类 exit 1）
        print(json.dumps({"error": f"ops_input_invalid: {ex}", "kind": type(ex).__name__},
                         ensure_ascii=False))
        return 1
    except (sqlite3.Error, OSError) as ex:
        print(json.dumps({"error": f"ops_env: {ex}", "kind": type(ex).__name__},
                         ensure_ascii=False))
        return 2
    finally:
        if store is not None:
            store.close()


if __name__ == "__main__":
    sys.exit(main())
