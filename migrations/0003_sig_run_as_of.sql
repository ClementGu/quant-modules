-- 0003_sig_run_as_of.sql  (v3.2.5 / C-v3.2.5-1 R3-A)
-- 前置：0001、0002 已应用。MINOR：只加列，不动 PK，不改 run_params_hash 算式。
BEGIN;
ALTER TABLE sig_run ADD COLUMN as_of TEXT NOT NULL DEFAULT '';
UPDATE sig_run SET as_of = data_as_of WHERE as_of = '';   -- 存量 run 均为实时跑，as_of 即 data_as_of
CREATE INDEX idx_sig_run_as_of ON sig_run(as_of);
COMMIT;
