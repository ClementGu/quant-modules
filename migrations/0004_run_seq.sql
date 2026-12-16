-- 0004_run_seq.sql  (v3.2.8 / R3-A 缺陷修复)
-- 前置：0001、0002、0003 已应用。run_seq 预留表：allocate_run_id 在 BEGIN IMMEDIATE 事务内
-- INSERT 占位持久化，避免两个并发 run 同 as_of 拿到同一 seq。允许 seq 缺口（cleanup_orphans 不清它）。
BEGIN;
CREATE TABLE IF NOT EXISTS run_seq (
  as_of TEXT NOT NULL,
  seq   INTEGER NOT NULL,
  PRIMARY KEY (as_of, seq)
);
COMMIT;
