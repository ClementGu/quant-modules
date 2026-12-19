-- 0007_ops_auth.sql  (第4单设计 v2.4 §5.1；风控授权 + 意图状态机 + 下单审计)
-- 未合并分支内新增，IF NOT EXISTS 幂等；状态迁移由 ops/auth.py 写 audit_log 留痕。
-- 本单不接实盘下单：exec_audit 仅由 DryRunAdapter 写。
BEGIN;
CREATE TABLE IF NOT EXISTS auth_grant (
  grant_id           TEXT PRIMARY KEY,            -- f"grant-{grant_date}-{seq:04d}"
  grant_date         TEXT NOT NULL,
  profile            TEXT NOT NULL,               -- 取值由 ops/risk.yaml profiles 定义
  status             TEXT NOT NULL CHECK (status IN ('NONE','GRANTED','ACTIVE','HALTED','EXPIRED','REVOKED')),
  single_max_cents   INTEGER NOT NULL,
  gross_max_cents    INTEGER NOT NULL,
  max_drawdown_pct   REAL,                        -- Q5：无账户接口时 NULL，不参与判定
  expires_at         TEXT NOT NULL,
  cooldown_until     TEXT,
  halt_reason        TEXT,
  created_at         TEXT NOT NULL,
  activated_at       TEXT,
  halted_at          TEXT,
  CHECK (single_max_cents >= 0 AND gross_max_cents >= 0)
);
CREATE TABLE IF NOT EXISTS auth_intent (
  intent_id     TEXT PRIMARY KEY,
  run_id        TEXT NOT NULL,
  grant_id      TEXT,
  market        TEXT NOT NULL,
  code          TEXT NOT NULL,
  side          TEXT NOT NULL CHECK (side IN ('buy','sell')),
  qty           INTEGER NOT NULL CHECK (qty > 0),
  order_type    TEXT NOT NULL CHECK (order_type IN ('market','limit')),
  limit_price   REAL,
  signal_date   TEXT NOT NULL,
  exec_date     TEXT NOT NULL,
  expire_date   TEXT NOT NULL,
  status        TEXT NOT NULL CHECK (status IN ('intent','risk_passed','waiting_confirm','confirmed','rejected','expired','executed')),
  reject_reason TEXT,
  risk1_json    TEXT NOT NULL,                    -- {positions_hash, equity_cents, checks:{R1..R8}, ref_close}
  risk2_json    TEXT,                             -- 闸二未执行必须为 NULL（A-17）
  created_at    TEXT NOT NULL,
  confirmed_at  TEXT,
  expires_at    TEXT NOT NULL,
  executed_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_auth_intent_date ON auth_intent(exec_date, status);
CREATE TABLE IF NOT EXISTS exec_audit (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  intent_id    TEXT NOT NULL,
  adapter      TEXT NOT NULL,
  action       TEXT NOT NULL CHECK (action IN ('place','query','cancel','abort_mismatch')),
                                               -- 门禁 N19：契约 enum 落 CHECK（同族一致）
  before_hash  TEXT,                              -- UI 适配器截图 sha256；dry_run 为 NULL
  after_hash   TEXT,
  detail_json  TEXT,
  ts           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_exec_audit_intent ON exec_audit(intent_id);
COMMIT;
