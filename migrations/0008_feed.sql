-- 0008_feed.sql  (第4单 v2.4 §6.5 / V16 V17 V27 V28)
-- 前置：0001~0005 已应用（0006/0007 属豆包分支，按文件名序自然衔接，无依赖）。
-- feed_degraded PK 为 (feed, as_of, seq)：对 06 §3.4 (feed, as_of, level) 的修订
--   ——同日同级别可多次出现（V16，同日 COOLING→RECOVERED→COOLING 不再撞键）。
-- feed_conflict.diff_pct 中点对称式（V17，R-5 裁定 A 案），前提见列注释（V23）。
-- CHECK 取值约束与 contracts/analytics/field_contract.yaml 对齐（门禁 #11；同 0001/0005 惯例）。
-- V27/V28（设计 v2.4）：feed_conflict PK 加 bar_ts、feed_snapshot PK 加 scope_hash；
-- PR 未合并 → 本文件就地修订（非新开 0009），开发库旧表直接重建、无回填。
BEGIN;
-- 门禁 P41：runner 按内容哈希重放本文件；仅 CREATE IF NOT EXISTS 会在旧结构库上跳过建表、
-- 留下缺 scope_hash/bar_ts 的表（写入即 no such column）。按文件头「直接重建、无回填」显式 DROP。
DROP TABLE IF EXISTS feed_snapshot;
DROP TABLE IF EXISTS feed_degraded;
DROP TABLE IF EXISTS feed_conflict;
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
