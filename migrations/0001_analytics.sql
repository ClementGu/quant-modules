-- quant-modules analytics.db 初始 DDL（详设 v3.1 §8，单一真相源）
-- 9 表 + 4 索引；全部 IF NOT EXISTS 幂等；只 CREATE，无 UPDATE/DELETE。
-- 执行前后由 core/analytics.py 写 schema_history。

CREATE TABLE IF NOT EXISTS sig_run (
  run_id                TEXT PRIMARY KEY,
  code_version          TEXT NOT NULL,
  run_params_hash       TEXT NOT NULL,
  combo_hash            TEXT NOT NULL,
  universe_hash         TEXT NOT NULL,
  limit_rules_hash      TEXT NOT NULL,
  data_as_of            TEXT NOT NULL,
  config_hash           TEXT NOT NULL,
  status                TEXT NOT NULL CHECK (status IN ('ok','degraded')),
  degraded_reasons_json TEXT NOT NULL,
  started_at            TEXT NOT NULL,
  finished_at           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sig_run_data_as_of ON sig_run(data_as_of);

CREATE TABLE IF NOT EXISTS sig (
  run_id       TEXT NOT NULL,
  module_id    TEXT NOT NULL,
  params_hash  TEXT NOT NULL,
  market       TEXT NOT NULL,
  code         TEXT NOT NULL,
  date         TEXT NOT NULL,
  direction    TEXT NOT NULL CHECK (direction IN ('long','short','observe')),
  score        REAL NOT NULL CHECK (score >= 0 AND score <= 1),
  confidence   REAL NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
  reason       TEXT NOT NULL,
  ttl_days     INTEGER NOT NULL CHECK (ttl_days >= 1),
  tags_json    TEXT NOT NULL,
  as_of        TEXT,
  inputs_hash  TEXT,
  trace_json   TEXT,
  PRIMARY KEY (run_id, module_id, params_hash, market, code, date)
);
CREATE INDEX IF NOT EXISTS idx_sig_code_date ON sig(code, date);
CREATE INDEX IF NOT EXISTS idx_sig_run_id ON sig(run_id);

CREATE TABLE IF NOT EXISTS sig_phase (
  run_id          TEXT NOT NULL,
  date            TEXT NOT NULL,
  phase           TEXT NOT NULL CHECK (phase IN ('cold','normal','ferment','climax','recede')),
  inputs_hash     TEXT NOT NULL,
  thresholds_json TEXT NOT NULL,
  PRIMARY KEY (run_id, date)
);

CREATE TABLE IF NOT EXISTS module_run (
  run_id    TEXT NOT NULL,
  module_id TEXT NOT NULL,
  status    TEXT NOT NULL CHECK (status IN ('running','ok','timeout','disabled')),
  cost_ms   INTEGER NOT NULL,
  min_freq  TEXT NOT NULL,
  used_freq TEXT NOT NULL,
  partial   INTEGER NOT NULL DEFAULT 0 CHECK (partial IN (0,1)),
  PRIMARY KEY (run_id, module_id)
);

CREATE TABLE IF NOT EXISTS sig_combo (
  run_id     TEXT NOT NULL,
  combo_id   TEXT NOT NULL,
  market     TEXT NOT NULL,
  code       TEXT NOT NULL,
  date       TEXT NOT NULL,
  direction  TEXT NOT NULL CHECK (direction IN ('long','short','observe')),
  score      REAL NOT NULL,
  confidence REAL NOT NULL,
  trace_json TEXT NOT NULL,
  PRIMARY KEY (run_id, combo_id, market, code, date)
);

CREATE TABLE IF NOT EXISTS universe_audit (
  run_id      TEXT PRIMARY KEY,
  rules_hash  TEXT NOT NULL,
  data_as_of  TEXT NOT NULL,
  pool_hash   TEXT NOT NULL,
  pool_count  INTEGER NOT NULL,
  counts_json TEXT NOT NULL,
  created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_universe_audit_rules ON universe_audit(rules_hash, data_as_of);

CREATE TABLE IF NOT EXISTS universe_pool (
  run_id TEXT NOT NULL,
  market TEXT NOT NULL,
  code   TEXT NOT NULL,
  PRIMARY KEY (run_id, market, code)
);

CREATE TABLE IF NOT EXISTS audit_log (
  ts          TEXT NOT NULL,
  actor       TEXT NOT NULL,
  action      TEXT NOT NULL,
  target      TEXT,
  detail_json TEXT,
  PRIMARY KEY (ts, actor, action)
);

CREATE TABLE IF NOT EXISTS schema_history (
  seq         INTEGER PRIMARY KEY,
  schema_hash TEXT NOT NULL,
  ts          TEXT NOT NULL
);
