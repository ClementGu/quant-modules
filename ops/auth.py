"""授权两档 + 状态机 + 熔断复位（第4单设计 v2.4 §5）。

合法迁移（§5.1 钉死，其余一律 DataError(1) invalid_state_transition）：
  auth_grant:  NONE→GRANTED→ACTIVE→{HALTED|EXPIRED|REVOKED}；复位=次日新建 GRANTED 行（旧行保持 HALTED）
  auth_intent: intent→risk_passed→waiting_confirm→{confirmed|expired}；
               confirmed→{executed|rejected}；risk_passed→rejected（闸二）；intent→rejected（闸一）
所有迁移写 audit_log（actor='ops'，action=grant/intent_<FROM>_to_<TO> / circuit_breaker / cooled_down）。
无时钟调用（S14）：now 由调用方注入（ISO 串）。
"""

from core.errors import DataError
from core.signal import canonical_json

GRANT_FLOW = {
    ("NONE", "GRANTED"), ("GRANTED", "ACTIVE"),
    ("ACTIVE", "HALTED"), ("ACTIVE", "EXPIRED"), ("ACTIVE", "REVOKED"),
    # 门禁26#1（low）：删 ("HALTED","GRANTED") 死边——resume 走 create_grant 新行，
    # 旧行保持 HALTED；此边从未被走，若被走 else 分支还会留 stale halt 元数据。
}
INTENT_FLOW = {
    ("intent", "risk_passed"), ("intent", "rejected"),
    ("risk_passed", "waiting_confirm"), ("risk_passed", "rejected"),
    ("waiting_confirm", "confirmed"), ("waiting_confirm", "expired"),
    # 熔断/完整性异常落在 waiting_confirm 窗口内时必须能拒绝（05 门禁 #1 实测崩溃）；
    # 设计 §5.1 迁移清单缺此边，已登记为 v2.5 勘误候选（不是发明：halted 分支只有此边可走）。
    ("waiting_confirm", "rejected"),
    ("confirmed", "executed"), ("confirmed", "rejected"),
}


def _audit(conn, clock, action, target, detail):
    conn.execute(
        "INSERT INTO audit_log (ts, actor, action, target, detail_json) VALUES (?,?,?,?,?)",
        (clock(), "ops", action, target, canonical_json(detail)))


def grant_transition(conn, grant_id, frm, to, clock, reason=None, cooldown_min=30):
    if (frm, to) not in GRANT_FLOW:
        raise DataError(f"invalid_state_transition: auth_grant {grant_id} {frm}→{to}")
    now = clock()
    # 门禁26#17（medium）：只验 (frm,to) 不读行上实际 status——stale frm 也能迁移并
    # 写假 from 进审计。先读实况再判，与各调用点（halt/resume 均先读）口径一致。
    row = conn.execute("SELECT status FROM auth_grant WHERE grant_id=?", (grant_id,)).fetchone()
    if row is None or row["status"] != frm:
        raise DataError(f"invalid_state_transition: auth_grant {grant_id} 实际 status="
                        f"{row['status'] if row else 'absent'} ≠ {frm}")
    # 显式分支（不用动态拼列名）
    if to == "ACTIVE":
        conn.execute("UPDATE auth_grant SET status='ACTIVE', activated_at=? WHERE grant_id=?", (now, grant_id))
    elif to == "HALTED":
        # 门禁 P6：冷却时长来自 risk.yaml.cooldown_min（调用方传入），不再写死 30
        conn.execute("UPDATE auth_grant SET status='HALTED', halted_at=?, halt_reason=?, cooldown_until=? "
                     "WHERE grant_id=?", (now, reason, _plus_min(now, cooldown_min), grant_id))
    else:
        conn.execute("UPDATE auth_grant SET status=?, halt_reason=COALESCE(?, halt_reason) WHERE grant_id=?",
                     (to, reason, grant_id))
    _audit(conn, clock, f"grant_{frm}_to_{to}", grant_id,
           {"grant_id": grant_id, "from": frm, "to": to, "reason": reason})


def intent_transition(conn, intent_id, frm, to, clock, reason=None, extra=None):
    if (frm, to) not in INTENT_FLOW:
        raise DataError(f"invalid_state_transition: auth_intent {intent_id} {frm}→{to}")
    now = clock()
    # 门禁26#17（medium）：先读行上实际 status（与 halt/resume 的守卫一致），再带
    # AND status=? 落 UPDATE，rowcount=0 即拒绝——状态机不可被 stale frm 绕过。
    row = conn.execute("SELECT status FROM auth_intent WHERE intent_id=?", (intent_id,)).fetchone()
    if row is None or row["status"] != frm:
        raise DataError(f"invalid_state_transition: auth_intent {intent_id} 实际 status="
                        f"{row['status'] if row else 'absent'} ≠ {frm}")
    col = {"confirmed": "confirmed_at", "executed": "executed_at"}.get(to)
    # 门禁 P46/P48：reject_reason 语义是拒绝原因——仅 to=='rejected' 落列；daily_grant 等
    # 迁移 reason 只进 audit detail。此前 COALESCE 无差别写列，confirmed/executed 行被挂 reason。
    # 终态失败（rejected/expired）落原因；confirmed/executed 等成功迁移 reason 只进审计。
    cur = conn.execute("UPDATE auth_intent SET status=?, reject_reason=? "
                       "WHERE intent_id=? AND status=?",
                       (to, reason if to in ("rejected", "expired") else None, intent_id, frm))
    if cur.rowcount == 0:   # SELECT 与 UPDATE 之间被并发改写——同样拒绝，不写假审计
        raise DataError(f"invalid_state_transition: auth_intent {intent_id} 并发状态漂移 {frm}→{to}")
    if col:
        conn.execute(f"UPDATE auth_intent SET {col}=? WHERE intent_id=?", (now, intent_id))
    detail = {"intent_id": intent_id, "from": frm, "to": to, "reason": reason}
    if extra:
        detail.update(extra)
    _audit(conn, clock, f"intent_{frm}_to_{to}", intent_id, detail)


def _plus_min(iso, minutes):
    from datetime import datetime, timedelta
    d = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    return (d + timedelta(minutes=minutes)).isoformat()


def create_grant(conn, grant_date, profile, single_max_cents, gross_max_cents,
                 clock, expires_at=None):
    """新建当日授权（NONE 语义起点 → GRANTED → ACTIVE）。grant_id seq 当日 MAX+1。"""
    # 门禁 N33：同日重复 grant 会产生双 ACTIVE（active_grant 取最大 id，旧行仍在放行）——
    # 已有未失效 ACTIVE/GRANTED 即拒绝，显式要求先 halt/expire
    # 门禁21#20（high）：HALTED 也在 busy 集——halt 后同日重跑 grant 不得绕过
    # resume 的「次日+冷却+--yes」三条件静默重建 ACTIVE
    busy = conn.execute("SELECT grant_id, status FROM auth_grant WHERE grant_date=? AND status IN "
                        "('ACTIVE','GRANTED','HALTED') ORDER BY grant_id DESC LIMIT 1", (grant_date,)).fetchone()
    if busy is not None:
        raise DataError(f"grant_already_active: {grant_date} 已存在授权 {busy['grant_id']}"
                        f"（状态 {busy['status']}；HALTED 请走 resume——需次日+冷却已过+--yes，"
                        "同日重建会静默重置熔断）")
    seq = (conn.execute("SELECT MAX(CAST(substr(grant_id,-4) AS INTEGER)) FROM auth_grant "
                        "WHERE grant_date=?", (grant_date,)).fetchone()[0] or 0) + 1
    gid = f"grant-{grant_date}-{seq:04d}"
    now = clock()
    conn.execute(
        "INSERT INTO auth_grant (grant_id, grant_date, profile, status, single_max_cents, "
        "gross_max_cents, max_drawdown_pct, expires_at, created_at) "
        "VALUES (?,?,?,?,?,?,NULL,?,?)",
        (gid, grant_date, profile, "GRANTED", single_max_cents, gross_max_cents,
         expires_at or f"{grant_date}T23:59:59", now))
    _audit(conn, clock, "grant_NONE_to_GRANTED", gid,
           {"grant_id": gid, "profile": profile, "single_max_cents": single_max_cents,
            "gross_max_cents": gross_max_cents})
    grant_transition(conn, gid, "GRANTED", "ACTIVE", clock)
    return gid


def active_grant(conn, grant_date, now):
    """取当日 ACTIVE 授权；expires_at 过点自动置 EXPIRED（读侧惰性迁移）。"""
    row = conn.execute("SELECT grant_id, grant_date, profile, status, single_max_cents, gross_max_cents, max_drawdown_pct, expires_at, cooldown_until, halt_reason, created_at, activated_at, halted_at FROM auth_grant WHERE grant_date=? AND status='ACTIVE' "
                       "ORDER BY grant_id DESC LIMIT 1", (grant_date,)).fetchone()
    if row is None:
        return None
    if str(row["expires_at"])[:19] < str(now)[:19]:
        grant_transition(conn, row["grant_id"], "ACTIVE", "EXPIRED", lambda: now, "expired_at")
        return None
    return dict(row)


def halt(conn, grant_id, clock, reason="manual", cooldown_min=30):
    row = conn.execute("SELECT status FROM auth_grant WHERE grant_id=?", (grant_id,)).fetchone()
    if row is None:
        raise DataError(f"grant_not_found: {grant_id}")
    if row["status"] != "ACTIVE":
        raise DataError(f"invalid_state_transition: auth_grant {grant_id} {row['status']}→HALTED")
    grant_transition(conn, grant_id, "ACTIVE", "HALTED", clock, reason, cooldown_min=cooldown_min)


def resume(conn, grant_id, clock, yes=False):
    """次日 + 冷却期满 + 人工 --yes 三条件；满足后新建 GRANTED 行（旧行保持 HALTED）。"""
    if not yes:
        raise DataError("resume_requires_yes: 复位必须显式 --yes（06 §6.3 双条件）")
    row = conn.execute("SELECT grant_id, grant_date, profile, status, single_max_cents, gross_max_cents, max_drawdown_pct, expires_at, cooldown_until, halt_reason, created_at, activated_at, halted_at FROM auth_grant WHERE grant_id=?", (grant_id,)).fetchone()
    if row is None or row["status"] != "HALTED":
        raise DataError(f"resume_not_halted: {grant_id}")
    now = clock()
    if str(row["halted_at"])[:10] >= now[:10]:
        raise DataError(f"halted_same_day: {grant_id} 当日不得恢复（06 C12）")
    if row["cooldown_until"] and str(row["cooldown_until"]) > now:
        raise DataError(f"cooldown_not_elapsed: until={row['cooldown_until']} now={now}")
    gid = create_grant(conn, now[:10], row["profile"], row["single_max_cents"],
                       row["gross_max_cents"], clock)
    _audit(conn, clock, "cooled_down", gid, {"from_grant": grant_id, "new_grant": gid})
    return gid


# ---- 熔断评估（§5.3，触发源只用可达信号，V19） ----

def exec_integrity_violation(conn, day):
    """两个可达信号：已执行但无 place 审计；当日存在 abort_mismatch 行。"""
    a = conn.execute(
        "SELECT intent_id FROM auth_intent WHERE status='executed' AND substr(executed_at,1,10)=? "
        "AND NOT EXISTS (SELECT 1 FROM exec_audit e WHERE e.intent_id=auth_intent.intent_id "
        "AND e.action='place')", (day,)).fetchall()
    b = conn.execute("SELECT intent_id FROM exec_audit WHERE action='abort_mismatch' "
                     "AND substr(ts,1,10)=?", (day,)).fetchall()
    return [r[0] for r in a] + [r[0] for r in b]


def apply_integrity_halt(conn, day, clock, cooldown_min=30):
    v = exec_integrity_violation(conn, day)
    if not v:
        return None
    g = active_grant(conn, day, clock())
    if g is not None:
        halt(conn, g["grant_id"], clock, reason="exec_integrity", cooldown_min=cooldown_min)
    _audit(conn, clock, "circuit_breaker", day,
           {"trigger": "exec_integrity_violation", "signals": v[:10]})
    return v


def risk2_streak(conn, grant_id, day):   # 门禁 N4：risk_cfg 从未使用，删死参
    """同一 grant 当日按创建序尾部连续 risk2 拒绝计数（环境类不计数）。"""
    rows = conn.execute(
        "SELECT status, reject_reason FROM auth_intent WHERE grant_id=? AND exec_date=? "
        "ORDER BY rowid", (grant_id, day)).fetchall()
    streak = 0
    for r in reversed(rows):
        rr = r["reject_reason"]
        if r["status"] == "rejected" and rr in _risk2_reasons():
            streak += 1
        elif r["status"] == "rejected" and rr in _env_reasons():
            continue   # 门禁21#13：环境类拒绝既不计数也不打断连续链（docstring 语义）
        else:
            break
    return streak


def _env_reasons():
    from ops.risk import GATE2_ENV_REASONS   # 惰性导入避免环
    return set(GATE2_ENV_REASONS)


def _risk2_reasons():
    # 门禁 P23：计数原因集合与 ops.risk.GATE2_REJECT_REASONS 单一来源，不再两处元组
    from ops.risk import GATE2_REJECT_REASONS
    return GATE2_REJECT_REASONS


def maybe_break_risk2(conn, grant_id, day, risk_cfg, clock):
    if grant_id is None:
        return
    if risk2_streak(conn, grant_id, day) >= risk_cfg["risk2_streak_break"]:
        row = conn.execute("SELECT status FROM auth_grant WHERE grant_id=?", (grant_id,)).fetchone()
        if row and row["status"] == "ACTIVE":
            # 门禁 N24：冷却时长走 risk.yaml，不再吃默认 30
            halt(conn, grant_id, clock, reason="risk2_streak",
                 cooldown_min=int(risk_cfg["cooldown_min"]))


def check_grant_breach(conn, grant, day, clock, cooldown_min=30):
    """Σ 当日 confirmed 买入金额 > gross_max_cents → HALTED grant_breach。"""
    if grant is None:
        return
    total = conn.execute(
        "SELECT COALESCE(SUM(json_extract(risk1_json,'$.amount_cents')), 0) FROM auth_intent "
        "WHERE grant_id=? AND exec_date=? AND status IN ('confirmed','executed') AND side='buy'",
        (grant["grant_id"], day)).fetchone()[0]
    if total > grant["gross_max_cents"]:
        # 门禁 N25：同 N24
        halt(conn, grant["grant_id"], clock, reason="grant_breach", cooldown_min=cooldown_min)
