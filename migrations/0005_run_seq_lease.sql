-- 0005_run_seq_lease.sql  (v3.2.10 / C-v3.2.10-1 门禁 high：cleanup_orphans 并发删 in-flight 行)
-- 前置：0001~0004 已应用。MINOR：只加列，不动 PK，不动哈希公式。
-- run_seq 增加租约两列：
--   state       ∈ {'open','closed'}：open = 该 run_id 仍在跑（3.3 分配 → 5 落库/失败释放），closed = 已结束
--   lease_until : 分配时刻 + RUN_LEASE_SECONDS（ISO8601 UTC）；超时视为进程已死，允许清孤儿
-- 存量行默认 closed（0004 期占位不持租约，不影响既有库）。
-- cleanup_orphans 的「活跃判定」= run_id 不在 sig_run 且 run_seq.state='open' 且 lease_until > now → 不删。
BEGIN;
ALTER TABLE run_seq ADD COLUMN state TEXT NOT NULL DEFAULT 'closed' CHECK (state IN ('open','closed'));
ALTER TABLE run_seq ADD COLUMN lease_until TEXT;
COMMIT;
