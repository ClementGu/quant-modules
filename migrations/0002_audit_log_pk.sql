-- 0002_audit_log_pk.sql  (v3.2 / C-v3.2-1)
-- 前置：0001 已应用（PR#1 merge_sha 68f47ab）。0001 文本不改。
-- 不是自幂等脚本：防重跑唯一依赖 runner 的 schema_history；禁止绕过 runner 直接 executescript。
BEGIN;
CREATE TABLE audit_log_v2 (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  ts          TEXT NOT NULL,
  actor       TEXT NOT NULL,
  action      TEXT NOT NULL,
  target      TEXT,
  detail_json TEXT
);
INSERT INTO audit_log_v2 (ts, actor, action, target, detail_json)
  SELECT ts, actor, action, target, detail_json FROM audit_log
  ORDER BY ts, actor, action;   -- 旧 PK 保证业务三元组不重复，灌入无冲突；id 按此序分配
DROP TABLE audit_log;
ALTER TABLE audit_log_v2 RENAME TO audit_log;
CREATE INDEX idx_audit_log_ts_actor_action ON audit_log(ts, actor, action);
COMMIT;
