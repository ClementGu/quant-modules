"""OrderIntent 构造与落库（第4单设计 v2.4 §4.2）。

- 买入意图只取 sig_combo direction='long'（observe/short 不产，A 股首版不做空）。
- 卖出（V13）：实盘首版不自动退出；人工卖出经 manual_sell_intent() 构造
  （reason='manual'，signal_inputs 取 positions_hash，V20）。
- 幂等（A-20）：intent_id = sha256(canonical_json([run_id, signal_id, exec_date, seq, qty]))；
  auth_intent 以 intent_id 为主键，重复 plan 返回既有行、不新增。
- 本模块无时钟：created_at 由调用方注入 clock()。
"""

import hashlib
from dataclasses import dataclass, field

from core.errors import DataError
from core.signal import canonical_json


@dataclass(frozen=True)
class OrderIntent:
    intent_id: str
    run_id: str
    signal_id: str
    combo_id: str
    market: str
    code: str
    side: str               # buy | sell
    qty: int                # 已按 lot_size 取整
    order_type: str         # market | limit
    limit_price: float
    band: tuple
    signal_date: str
    exec_date: str
    expire_date: str
    reason: str
    score: float
    confidence: float
    ref_close: float
    lot_size: int
    risk1: dict = field(default_factory=dict)

    # 门禁 P26：原 to_json 无调用方且自相矛盾（band 声明 tuple 化又被同法过滤掉），删除；
    # 审计序列化唯一入口是 auth_intent 行（risk1_json / risk2_json）。


def make_intent_id(run_id, signal_id, exec_date, seq, qty):
    return hashlib.sha256(canonical_json(
        [run_id, signal_id, exec_date, int(seq), int(qty)]).encode("utf-8")).hexdigest()


def _next_trading(calendar, day):
    for d in calendar:
        if d > day:
            return d
    return None


def build_plan(conn, run_id, positions, risk_cfg, sizing, calendar,
               boards, last_closes, exec_ref_closes, bar_amounts, clock, seq_base=0,
               grant=None):
    """从 sig_combo 产买入意图并过闸一（§4.1 顺序）。

    返回 (intents, rejected)。intents 已写库（status risk_passed 或 rejected）。
    calendar: 交易日升序；boards: {(market,code): board}；exec_ref_closes/bar_amounts:
    信号日收盘与当日成交额（sizing 与 R11 参考，来自日线）。
    """
    from ops.risk import gate_one
    from core.backtest.matching import order_qty

    # 门禁26#21（M21）：(market,code,date) 多 combo 并列行的次序必须确定——seq 进
    # intent_id，tie 顺序漂移会破 A-20 幂等（两次 plan 同行为不同 id → 重复插入）。
    rows = conn.execute(
        "SELECT combo_id, market, code, date, score, confidence FROM sig_combo "
        "WHERE run_id=? AND direction='long' ORDER BY market, code, date, combo_id", (run_id,)).fetchall()
    if not rows:
        raise DataError(f"run_not_found 或该 run 无 long 组合行: run_id={run_id}")
    intents, rejected = [], []
    # 门禁 N14：equity 是循环不变量，提出逐行重算
    eq_all = _equity(positions, last_closes)
    # 门禁26#26（high）：sig_combo PK 含 combo_id，同标的多组合各产一行——单条过 R1
    # 合计可超限、现金重复计。批内维护 working copy（持仓+现金），后续意图按累计判定。
    work_pos = {"as_of": positions["as_of"], "hash": positions["hash"],
                "capital_cents": int(positions["capital_cents"]),
                "positions": [dict(p) for p in positions["positions"]]}
    for i, r in enumerate(rows):
        key = (r["market"], r["code"])
        ref = exec_ref_closes.get(key)
        if ref is None:
            rejected.append({"market": r["market"], "code": r["code"], "stage": "plan",
                             "reason": "no_signal_day_close"})
            continue
        qty = order_qty(sizing, work_pos["capital_cents"], eq_all, ref,
                        bar_amounts.get(key) or 0)
        if qty <= 0:
            rejected.append({"market": r["market"], "code": r["code"], "stage": "plan",
                             "reason": "insufficient_size"})
            continue
        seq = seq_base + i
        sig_id = f"combo:{r['combo_id']}"
        ttl = int(risk_cfg["intent_ttl_days"])
        exec_day = _next_trading(calendar, r["date"]) or r["date"]
        # 门禁 P24：§4.2 公式第三元素是 exec_date——原实现传了 signal_date，改齐
        iid = make_intent_id(run_id, sig_id, exec_day, seq, qty)
        expire_day = (calendar[min(_idx(calendar, exec_day) + ttl, len(calendar) - 1)]
                      if exec_day in calendar else exec_day)
        it = OrderIntent(
            intent_id=iid, run_id=run_id, signal_id=sig_id, combo_id=r["combo_id"],
            market=r["market"], code=r["code"], side="buy", qty=int(qty),
            order_type="market", limit_price=None, band=(), signal_date=r["date"],
            exec_date=exec_day, expire_date=expire_day,
            reason=f"combo:{r['combo_id']}", score=float(r["score"]),
            confidence=float(r["confidence"]), ref_close=float(ref),
            lot_size=sizing.lot_size)
        # 门禁21#11(M11)：plan 期此前恒传 grant=None，R8（授权不得宽于硬上限）
        # 只在 grant 创建时用近似权益查一次——这里用次日 ACTIVE 授权复查。
        checks, rej = gate_one(it, risk_cfg, work_pos, last_closes, grant,
                               _day_orders(conn, exec_day, iid), boards.get(key),
                               meta_ok=key in boards, is_trading_day=exec_day > r["date"])
        it = OrderIntent(**{**it.__dict__, "risk1": {
            "positions_hash": positions["hash"],
            "equity_cents": eq_all,
            "amount_cents": int(round(it.qty * it.ref_close * 100)),
            "ref_close": it.ref_close, "checks": checks}})
        status = "rejected" if rej else "risk_passed"
        persisted = _upsert_intent(conn, it, status, rej, clock)
        # 门禁 P36：重复 plan 命中既有行时归属以库内实况为准，返回清单与 DB 不再互相矛盾
        eff = persisted["status"] if persisted else status
        if eff == "rejected":
            rejected.append({"intent_id": it.intent_id, "market": it.market,
                             "code": it.code, "stage": "gate1",
                             "reason": persisted["reject_reason"] or rej})
        elif eff in ("risk_passed", "waiting_confirm", "confirmed", "executed"):
            intents.append(persisted)
            # 门禁26#26（high）：通过即占用批次预算——同标的合并计数、现金扣减
            amt = int(round(int(it.qty) * float(it.ref_close) * 100))
            for q in work_pos["positions"]:
                if (q["market"], q["code"]) == (it.market, it.code):
                    q["qty"] = int(q["qty"]) + int(it.qty)
                    break
            else:
                work_pos["positions"].append(
                    {"market": it.market, "code": it.code, "qty": int(it.qty),
                     "buy_date": it.signal_date, "buy_price": float(it.ref_close)})
            work_pos["capital_cents"] -= amt
        else:
            # 门禁 N12：expired/intent 等中间/终态不再两头不落——归入 rejected 供调用方感知
            rejected.append({"intent_id": it.intent_id, "market": it.market,
                             "code": it.code, "stage": "replan",
                             "reason": persisted["reject_reason"] or f"stale_status_{eff}"})
    return intents, rejected


def manual_sell_intent(conn, market, code, qty, exec_date, expire_date, positions,
                       risk_cfg, sizing, boards, last_closes, clock, lot_size=None):
    """V13 人工卖出意图（首版唯一卖出来源）；signal_inputs 用 positions_hash（V20）。"""
    from ops.risk import gate_one
    # 门禁26#13（low，L13）：qty<=0 会过 _upsert 的 INSERT 撞 auth_intent.qty CHECK
    # （裸 IntegrityError）——构造前类型化拒绝
    if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
        raise DataError(f"plan_invalid_qty: 卖出数量必须为正整数，got {qty!r}")
    ls = lot_size or sizing.lot_size
    sig_id = f"manual|{exec_date}|{market}|{code}"
    iid = make_intent_id("manual", sig_id, exec_date, 0, qty)
    # 门禁 N34：缺参考价守卫前移到构造之前（0.0 不再进 float() 假通过）
    ref = last_closes.get((market, code))
    if ref is None:
        # 门禁 P37/N34：缺参考价显式作废（与 build_plan no_signal_day_close 同规）
        it = OrderIntent(intent_id=iid, run_id="manual", signal_id=sig_id, combo_id=None,
                         market=market, code=code, side="sell", qty=int(qty),
                         order_type="market", limit_price=None, band=(),
                         signal_date=exec_date, exec_date=exec_date, expire_date=expire_date,
                         reason="manual", score=1.0, confidence=1.0,
                         ref_close=0.0, lot_size=ls)
        it = OrderIntent(**{**it.__dict__, "risk1": {
            "positions_hash": positions["hash"], "equity_cents": _equity(positions, last_closes),
            "amount_cents": 0, "ref_close": None, "checks": {}}})
        _upsert_intent(conn, it, "rejected", "manual_no_last_close", clock)
        return it, "manual_no_last_close"
    it = OrderIntent(intent_id=iid, run_id="manual", signal_id=sig_id, combo_id=None,
                     market=market, code=code, side="sell", qty=int(qty),
                     order_type="market", limit_price=None, band=(),
                     signal_date=exec_date, exec_date=exec_date, expire_date=expire_date,
                     reason="manual", score=1.0, confidence=1.0,
                     ref_close=float(ref), lot_size=ls)
    it = OrderIntent(**{**it.__dict__, "risk1": {
        "positions_hash": positions["hash"],
        "equity_cents": _equity(positions, last_closes),
        "amount_cents": int(round(it.qty * it.ref_close * 100)),
        "ref_close": it.ref_close, "checks": {}}})
    checks, rej = gate_one(it, risk_cfg, positions, last_closes, None,
                           _day_orders(conn, exec_date, iid), boards.get((market, code)),
                           meta_ok=(market, code) in boards, is_trading_day=True)
    it = OrderIntent(**{**it.__dict__, "risk1": {**it.risk1, "checks": checks}})
    persisted = _upsert_intent(conn, it, "rejected" if rej else "risk_passed", rej, clock)
    # 门禁 N30：返回值以持久化行实况为准（重复发起不报与 DB 矛盾的状态）
    if persisted["status"] == "rejected":
        return it, persisted["reject_reason"] or rej
    return it, None


def _idx(cal, d):
    return cal.index(d) if d in cal else len(cal) - 1


def _equity(positions, last_closes):
    from ops.risk import compute_equity
    return compute_equity(positions, last_closes)


def _day_orders(conn, day, exclude_id=None):
    # 门禁 P36：R3 计数排除本意图自身行（重复 plan 不自增配额）
    if exclude_id:
        return conn.execute("SELECT COUNT(*) FROM auth_intent WHERE exec_date=? AND status NOT IN "
                            "('rejected','expired') AND intent_id<>?", (day, exclude_id)).fetchone()[0]
    return conn.execute("SELECT COUNT(*) FROM auth_intent WHERE exec_date=? AND status NOT IN "
                        "('rejected','expired')", (day,)).fetchone()[0]


_AI_COLS = ("intent_id, run_id, grant_id, market, code, side, qty, order_type, limit_price, "
            "signal_date, exec_date, expire_date, status, reject_reason, risk1_json, risk2_json, "
            "created_at, confirmed_at, expires_at, executed_at")


# 门禁26#9（low，L9）：列清单唯一来源对外暴露——scripts/ops.py 不再二次内联，
# 迁移改列时所有读取方同点生效。
AI_COLS = _AI_COLS


def _upsert_intent(conn, it, status, rej, clock):
    """A-20 幂等：intent_id 已存在 → 原样返回既有行（不更新、不新增）。"""
    now = clock()
    # 门禁 N13：单次全行 SELECT 兼作存在性探测；列清单常量化不再双份内联
    row = conn.execute(f"SELECT {_AI_COLS} FROM auth_intent WHERE intent_id=?",
                       (it.intent_id,)).fetchone()
    if row is not None:
        return dict(row)
    conn.execute(
        "INSERT INTO auth_intent (intent_id, run_id, grant_id, market, code, side, qty, "
        "order_type, limit_price, signal_date, exec_date, expire_date, status, reject_reason, "
        "risk1_json, risk2_json, created_at, expires_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,?,?)",
        (it.intent_id, it.run_id, None, it.market, it.code, it.side, it.qty,
         it.order_type, it.limit_price, it.signal_date, it.exec_date, it.expire_date,
         "intent", None, canonical_json(it.risk1), now, it.expire_date + "T23:59:59"))
    if status != "intent":
        from ops.auth import intent_transition
        intent_transition(conn, it.intent_id, "intent", status, clock, rej)
    row = conn.execute("SELECT intent_id, run_id, grant_id, market, code, side, qty, order_type, limit_price, signal_date, exec_date, expire_date, status, reject_reason, risk1_json, risk2_json, created_at, confirmed_at, expires_at, executed_at FROM auth_intent WHERE intent_id=?", (it.intent_id,)).fetchone()
    return dict(row)
