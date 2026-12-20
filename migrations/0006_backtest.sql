-- 0006_backtest.sql  (第4单设计 v2.2 §3.9：回测四表 + 回测编号表)
-- 只增不改：不动 0001~0005 的任何表。
-- bt_seq 只有两列、无状态/租约：回测结果在结束时一个事务写入（§3.10），
-- 进程被杀时库里没有半截数据，不存在需要清理的对象，租约没有读取方。
CREATE TABLE IF NOT EXISTS bt_seq (
  scope TEXT NOT NULL,
  seq   INTEGER NOT NULL,
  PRIMARY KEY (scope, seq)
);

CREATE TABLE IF NOT EXISTS bt_run (
  bt_id                TEXT PRIMARY KEY,
  code_version         TEXT NOT NULL,
  bt_params_hash       TEXT NOT NULL,
  combo_id             TEXT NOT NULL,
  combo_hash           TEXT NOT NULL,
  bt_universe_agg_hash TEXT NOT NULL,
  limit_rules_hash     TEXT NOT NULL,
  cost_profile_hash    TEXT NOT NULL,
  data_as_of           TEXT NOT NULL,
  start_date           TEXT NOT NULL,
  end_date             TEXT NOT NULL,
  status               TEXT NOT NULL CHECK (status IN ('ok','degraded')),
  degraded_reasons_json TEXT NOT NULL,
  cost_complete        INTEGER NOT NULL CHECK (cost_complete IN (0,1)),
  capital_initial_cents INTEGER NOT NULL,
  capital_final_cents   INTEGER NOT NULL,
  started_at           TEXT NOT NULL,
  finished_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bt_day (
  bt_id        TEXT NOT NULL,
  date         TEXT NOT NULL,
  cash_cents   INTEGER NOT NULL,
  market_value_cents INTEGER NOT NULL,
  equity_cents INTEGER NOT NULL,
  n_positions  INTEGER NOT NULL,
  n_signals    INTEGER NOT NULL,
  n_orders     INTEGER NOT NULL,
  n_fills      INTEGER NOT NULL,
  n_rejected   INTEGER NOT NULL,
  n_signals_dup INTEGER NOT NULL DEFAULT 0,
  phase        TEXT NOT NULL,
  gate_blocked INTEGER NOT NULL CHECK (gate_blocked IN (0,1)),
  inputs_hash  TEXT NOT NULL,
  degraded_reasons_json TEXT NOT NULL,
  PRIMARY KEY (bt_id, date)
);

-- 买入行 signal_inputs_hash 取当日该组合输出的行级哈希；卖出行取持仓快照哈希（§3.9）。
CREATE TABLE IF NOT EXISTS bt_trade (
  bt_id            TEXT NOT NULL,
  trade_id         TEXT NOT NULL,
  market           TEXT NOT NULL,
  code             TEXT NOT NULL,
  side             TEXT NOT NULL CHECK (side IN ('buy','sell')),
  signal_date      TEXT NOT NULL,
  exec_date        TEXT NOT NULL,
  qty              INTEGER,
  price            REAL,
  amount_cents     INTEGER,
  commission_cents INTEGER,
  stamp_tax_cents  INTEGER,
  transfer_fee_cents INTEGER,
  slippage_cents   INTEGER,
  exit_reason      TEXT,
  status           TEXT NOT NULL CHECK (status IN ('filled','rejected','expired')),
  reject_reason    TEXT,
  score            REAL NOT NULL,
  signal_inputs_hash TEXT NOT NULL,
  PRIMARY KEY (bt_id, trade_id)
);
CREATE INDEX IF NOT EXISTS idx_bt_trade_code ON bt_trade(code, exec_date);

CREATE TABLE IF NOT EXISTS bt_metric (
  bt_id                TEXT PRIMARY KEY,
  n_days               INTEGER NOT NULL,
  n_orders             INTEGER NOT NULL,
  n_fills              INTEGER NOT NULL,
  n_rejected           INTEGER NOT NULL,
  n_closed             INTEGER NOT NULL,
  total_return_pct     REAL,
  annualized_return_pct REAL,
  max_drawdown_pct     REAL,
  max_dd_peak          TEXT,
  max_dd_end           TEXT,
  sharpe_annualized    REAL,   -- 年化口径（日收益×√252，门禁26#12 更名自证；本分支未合并，就地改
  win_rate             REAL,
  avg_win_pct          REAL,
  avg_loss_pct         REAL,
  profit_factor        REAL,
  avg_hold_days        REAL,
  turnover_total       REAL,
  total_fee_cents      INTEGER NOT NULL,
  by_year_json         TEXT NOT NULL,
  relative_rank_only   INTEGER NOT NULL CHECK (relative_rank_only IN (0,1))
);
