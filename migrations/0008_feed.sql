-- 0008_feed.sql  (第4单 v2.4 §6.5 / V16 V17 V27 V28)
-- 前置：0001~0005 已应用（0006/0007 属豆包分支，按文件名序自然衔接，无依赖）。
-- feed_degraded PK 为 (feed, as_of, seq)：对 06 §3.4 (feed, as_of, level) 的修订
--   ——同日同级别可多次出现（V16，同日 COOLING→RECOVERED→COOLING 不再撞键）。
-- feed_conflict.diff_pct 中点对称式（V17，R-5 裁定 A 案），前提见列注释（V23）。
-- CHECK 取值约束与 contracts/analytics/field_contract.yaml 对齐（门禁 #11；同 0001/0005 惯例）。
-- V27/V28（设计 v2.4）：feed_conflict PK 加 bar_ts、feed_snapshot PK 加 scope_hash。
-- 门禁21#7(M7)：本文件曾无条件 DROP 三表——runner 按内容哈希重放，任何后续改动
-- 都会把「schema 已是新结构」的库的快照/降级/冲突审计历史整体清零（含从 main 7a4ccbc
-- 建库再跑本分支的常规路径），SQL 内无法按 PRAGMA 条件建表，故撤 DROP。
-- 代价与规程：若你的库应用过缺 V27/V28 列的中间修订，需手动一次性
--   DROP TABLE feed_snapshot; DROP TABLE feed_degraded; DROP TABLE feed_conflict;
--   再重跑 migrate（缺列写入已由 router 归 feed_schema_missing 诊断，不会静默）。
-- 本文件合并后即冻结：此后任何 schema 演进一律新增 0009+，不得回改。
BEGIN;
CREATE TABLE IF NOT EXISTS feed_snapshot (
  feed          TEXT NOT NULL,
  freq          TEXT NOT NULL,
  bar_close_ts  TEXT NOT NULL,
  version       TEXT,
  hash          TEXT NOT NULL,          -- sha256(canonical_json(bars 去敏感字段))
  uri           TEXT,                   -- 仅摘要/派生数据定位；不存原始付费数据
  rows          INTEGER NOT NULL,
  manifest_json TEXT NOT NULL,
  unit_price    REAL,
  fetched_at    TEXT NOT NULL,
  scope_hash    TEXT NOT NULL,          -- V28：请求 symbols 集合的规范化哈希（去重+排序，调用顺序无关）
  PRIMARY KEY (feed, freq, bar_close_ts, scope_hash),
  CHECK (rows >= 0)
);
CREATE TABLE IF NOT EXISTS feed_degraded (
  feed          TEXT NOT NULL,
  as_of         TEXT NOT NULL,
  seq           INTEGER NOT NULL,       -- 该 feed 当日第几次状态迁移，BEGIN IMMEDIATE 内 MAX+1（V16）
  level         TEXT NOT NULL,          -- PRIMARY | SECONDARY | DEGRADED | COOLING | RECOVERED
  reason        TEXT NOT NULL,
  from_source   TEXT,
  to_source     TEXT,
  occurred_at   TEXT NOT NULL,
  recovered_at  TEXT,
  PRIMARY KEY (feed, as_of, seq),
  CHECK (level IN ('PRIMARY','SECONDARY','DEGRADED','COOLING','RECOVERED')),
  CHECK (seq >= 1)
);
CREATE TABLE IF NOT EXISTS feed_conflict (
  feed          TEXT NOT NULL,
  as_of         TEXT NOT NULL,
  symbol        TEXT NOT NULL,
  kept_source   TEXT NOT NULL,
  diff_pct      REAL NOT NULL,          -- |a−b|/((a+b)/2)；字段范围限非负（A 式前提），引入可为负字段前须重议公式
  hash_a        TEXT NOT NULL,          -- 摘要口径同 feed_snapshot.hash（sha256，非明文 bar）
  hash_b        TEXT NOT NULL,
  bar_ts        TEXT NOT NULL,          -- V27：冲突 bar 原始时间戳串（不截断到分钟）
  PRIMARY KEY (feed, as_of, symbol, bar_ts),
  CHECK (diff_pct >= 0)
);
COMMIT;
