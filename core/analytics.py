"""AnalyticsStore：analytics.db 唯一写者（详设 v3.2.2 §3.5 / §8）。"""

import hashlib
import json
import os
import sqlite3

from .context import system_now
from .errors import DataError, EnvError, _wrap_sqlite
from .signal import canonical_json, validate_signal

_MIGRATIONS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "migrations")

# C-v3.2.10-1：run_id 租约时长（秒）。run 从 3.3 分配到 5 落库之间，其 sig_phase/module_run 行
# 已提交但 sig_run 尚未落——并发 run 的 cleanup_orphans 必须靠「租约未过期」判定其在跑，不得删。
# [推断] 取值依据：三模块 cost_ms_budget 合计 2.4s，selector/DQ 为秒级；1800s ≈ 750× 预算，
# 仅硬崩溃（kill -9 / 断电）才会等租约过期后由下一次启动清理；正常失败走 abandon_run 立即释放。
RUN_LEASE_SECONDS = 1800


def format_run_id(as_of: str, seq: int) -> str:
    """§6.3 run_id 唯一格式化入口：f"{as_of}-{seq:04d}"（allocate / lease 反查 / cleanup 共用）。"""
    return f"{as_of}-{seq:04d}"


def compute_run_params_hash(modules, combo_hash, data_as_of, limit_rules_hash, code_version) -> str:
    """run 级复现键（§3.5 算式，写死）。modules: dict[module_id -> params_hash]。"""
    payload = {
        "modules": {k: modules[k] for k in sorted(modules)},
        "combo_hash": combo_hash,
        "data_as_of": data_as_of,
        "limit_rules_hash": limit_rules_hash,
        "code_version": code_version,
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


class AnalyticsStore:
    """analytics.db 唯一写者。__init__ 自动套用 migrations（幂等）。"""

    def __init__(self, db_path: str, clock=None, lease_seconds: int = RUN_LEASE_SECONDS):
        self.db_path = db_path
        self._clock = clock if clock is not None else system_now
        self._lease_seconds = int(lease_seconds)
        try:
            self._conn = sqlite3.connect(db_path)
        except sqlite3.Error as e:
            raise EnvError(f"analytics.db 不可打开/锁定: {db_path}: {e}") from e
        try:
            self._conn.row_factory = sqlite3.Row
            self.apply_migrations()
        except Exception:
            self._conn.close()
            raise

    @property
    def conn(self):
        return self._conn

    def close(self):
        self._conn.close()

    # ---- 迁移 ----

    def _check_migration_state(self):
        """C-v3.2.1：绕过 runner 直接 executescript(0002) 后，audit_log 首列已是 id 代理键
        但 schema_history 未记录 seq>=2 → 报 migration_state_inconsistent，不得静默通过。"""
        try:
            col = self._conn.execute("PRAGMA table_info(audit_log)").fetchone()
        except sqlite3.OperationalError:
            return  # audit_log 不存在（0001 尚未跑），正常
        if col is None or col["name"] != "id" or col["pk"] != 1:
            return  # 仍是 0001 的复合主键，正常
        try:
            max_seq = self._conn.execute("SELECT MAX(seq) FROM schema_history").fetchone()[0]
        except sqlite3.OperationalError:
            max_seq = None
        if max_seq is None or max_seq < 2:
            raise EnvError(
                "migration_state_inconsistent: audit_log 首列已是 id 代理键但 "
                "schema_history.seq < 2，疑似绕过 runner 直接执行了 0002 迁移"
            )

    @_wrap_sqlite
    def apply_migrations(self):
        self._check_migration_state()
        try:
            files = sorted(f for f in os.listdir(_MIGRATIONS_DIR) if f.endswith(".sql"))
        except OSError as e:
            raise EnvError(f"migrations 目录不可读: {_MIGRATIONS_DIR}: {e}") from e
        for fname in files:
            path = os.path.join(_MIGRATIONS_DIR, fname)
            with open(path, encoding="utf-8") as f:
                content = f.read()
            schema_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
            if self._migration_applied(schema_hash):
                continue
            self._conn.executescript(content)
            self._conn.execute(
                "INSERT INTO schema_history (schema_hash, ts) VALUES (?, ?)",
                (schema_hash, self._clock()),
            )
            self._conn.commit()

    def _migration_applied(self, schema_hash: str) -> bool:
        try:
            row = self._conn.execute(
                "SELECT 1 FROM schema_history WHERE schema_hash = ?", (schema_hash,)
            ).fetchone()
            return row is not None
        except sqlite3.OperationalError as exc:
            # 仅 no such table 视为「迁移尚未应用」返回 False；其余 re-raise，
            # 交由调用方 apply_migrations 的 @_wrap_sqlite 按 §3.6 映射（no such column→schema_missing 等）
            if "no such table" in str(exc).lower():
                return False
            raise exc

    # ---- 写方法（单事务，失败 rollback）----

    def _validate_degraded_reasons_json(self, degraded_reasons_json):
        """C-v3.2-10 写侧强校验：①json.loads 能解析；②结果是 list；③元素全 str。否则 DataError。"""
        try:
            parsed = json.loads(degraded_reasons_json)
        except (ValueError, TypeError) as e:
            raise DataError(f"degraded_json_invalid: {e}") from e
        if not isinstance(parsed, list) or not all(isinstance(x, str) for x in parsed):
            raise DataError("degraded_json_invalid: 必须是 JSON 字符串数组")
        return parsed

    @_wrap_sqlite
    def write_run(self, run_id, code_version, run_params_hash, combo_hash,
                  universe_hash, limit_rules_hash, data_as_of, as_of, config_hash,
                  status, degraded_reasons_json, started_at, finished_at):
        self._validate_degraded_reasons_json(degraded_reasons_json)
        with self._conn:
            self._conn.execute(
                "INSERT INTO sig_run (run_id, code_version, run_params_hash, combo_hash, "
                "universe_hash, limit_rules_hash, data_as_of, as_of, config_hash, status, "
                "degraded_reasons_json, started_at, finished_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (run_id, code_version, run_params_hash, combo_hash, universe_hash,
                 limit_rules_hash, data_as_of, as_of, config_hash, status,
                 degraded_reasons_json, started_at, finished_at),
            )

    @_wrap_sqlite
    def write_run_bundle(self, run_id, code_version, run_params_hash, combo_hash,
                         universe_hash, limit_rules_hash, data_as_of, as_of, config_hash,
                         status, degraded_reasons_json, started_at, finished_at,
                         signals, module_runs, combo_rows, pool_hash, pool_count,
                         counts_json, pool):
        """§6.1 步骤 5：单事务落 sig_run/sig/module_run/sig_combo/universe_audit/universe_pool。

        任一写失败整批回滚（0 行落地）。signals 逐条 validate，任一不过 → DataError。
        module_runs: [(module_id, status, cost_ms, min_freq, used_freq, partial)]。
        combo_rows: [(combo_id, market, code, date, direction, score, confidence, trace_json)]。
        """
        self._validate_degraded_reasons_json(degraded_reasons_json)
        sigs = list(signals)
        failures = []
        for s in sigs:
            errs = validate_signal(s)
            if errs:
                failures.append((s.module_id, s.code, s.date, errs))
        if failures:
            detail = "; ".join(f"{m}/{c}/{d}: {', '.join(e)}" for m, c, d, e in failures)
            raise DataError(f"signal validation failed ({len(failures)}): {detail}")
        with self._conn:
            self._conn.execute(
                "INSERT INTO sig_run (run_id, code_version, run_params_hash, combo_hash, "
                "universe_hash, limit_rules_hash, data_as_of, as_of, config_hash, status, "
                "degraded_reasons_json, started_at, finished_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (run_id, code_version, run_params_hash, combo_hash, universe_hash,
                 limit_rules_hash, data_as_of, as_of, config_hash, status,
                 degraded_reasons_json, started_at, finished_at),
            )
            self._conn.executemany(
                "INSERT INTO sig (run_id, module_id, params_hash, market, code, date, "
                "direction, score, confidence, reason, ttl_days, tags_json, as_of, "
                "inputs_hash, trace_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (run_id, s.module_id, s.params_hash, s.market, s.code, s.date,
                     s.direction, s.score, s.confidence, s.reason, s.ttl_days,
                     canonical_json(s.tags), s.as_of, s.inputs_hash,
                     canonical_json(s.trace) if s.trace is not None else None)
                    for s in sigs
                ],
            )
            for module_id, m_status, cost_ms, min_freq, used_freq, partial in module_runs:
                self._conn.execute(
                    "INSERT INTO module_run (run_id, module_id, status, cost_ms, min_freq, used_freq, partial) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (run_id, module_id, m_status, cost_ms, min_freq, used_freq, int(partial)),
                )
            for combo_id, market, code, date, direction, score, confidence, trace_json in combo_rows:
                self._conn.execute(
                    "INSERT INTO sig_combo (run_id, combo_id, market, code, date, direction, score, confidence, trace_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (run_id, combo_id, market, code, date, direction, score, confidence, trace_json),
                )
            self._conn.execute(
                "INSERT INTO universe_audit (run_id, rules_hash, data_as_of, pool_hash, pool_count, counts_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (run_id, universe_hash, data_as_of, pool_hash, pool_count, counts_json, self._clock()),
            )
            self._conn.executemany(
                "INSERT INTO universe_pool (run_id, market, code) VALUES (?, ?, ?)",
                [(run_id, market, code) for market, code in pool],
            )
            # C-v3.2.10-1：sig_run 落库即 run 结束，同一事务内关闭租约
            self._close_lease(self._conn, run_id, as_of)

    @staticmethod
    def _close_lease(conn, run_id: str, as_of: str) -> None:
        """关闭 run_id 对应的 run_seq 租约（state='closed'）。run_id 格式非 as_of-NNNN 时静默跳过。"""
        try:
            seq = int(run_id[len(as_of) + 1:])
        except (ValueError, TypeError):
            return
        if not run_id.startswith(as_of + "-"):
            return
        conn.execute(
            "UPDATE run_seq SET state='closed' WHERE as_of=? AND seq=? AND state='open'",
            (as_of, seq),
        )

    @_wrap_sqlite
    def write_signals(self, run_id, signals) -> None:
        sigs = list(signals)
        failures = []
        for s in sigs:
            errs = validate_signal(s)
            if errs:
                failures.append((s.module_id, s.code, s.date, errs))
        if failures:
            detail = "; ".join(
                f"{m}/{c}/{d}: {', '.join(e)}" for m, c, d, e in failures
            )
            raise DataError(f"signal validation failed ({len(failures)}): {detail}")
        with self._conn:
            self._conn.executemany(
                "INSERT INTO sig (run_id, module_id, params_hash, market, code, date, "
                "direction, score, confidence, reason, ttl_days, tags_json, as_of, "
                "inputs_hash, trace_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (run_id, s.module_id, s.params_hash, s.market, s.code, s.date,
                     s.direction, s.score, s.confidence, s.reason, s.ttl_days,
                     canonical_json(s.tags),
                     s.as_of, s.inputs_hash,
                     canonical_json(s.trace) if s.trace is not None else None)
                    for s in sigs
                ],
            )

    @_wrap_sqlite
    def write_phase(self, run_id, date, phase, inputs_hash, thresholds_json):
        with self._conn:
            self._conn.execute(
                "INSERT INTO sig_phase (run_id, date, phase, inputs_hash, thresholds_json) "
                "VALUES (?, ?, ?, ?, ?)",
                (run_id, date, phase, inputs_hash, thresholds_json),
            )

    @_wrap_sqlite
    def write_module_run(self, run_id, module_id, status, cost_ms, min_freq, used_freq, partial):
        with self._conn:
            self._conn.execute(
                "INSERT INTO module_run (run_id, module_id, status, cost_ms, min_freq, used_freq, partial) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (run_id, module_id, status, cost_ms, min_freq, used_freq, int(partial)),
            )

    @_wrap_sqlite
    def write_combo(self, run_id, combo_id, market, code, date, direction, score, confidence, trace_json):
        with self._conn:
            self._conn.execute(
                "INSERT INTO sig_combo (run_id, combo_id, market, code, date, direction, score, confidence, trace_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (run_id, combo_id, market, code, date, direction, score, confidence, trace_json),
            )

    @_wrap_sqlite
    def write_universe_audit(self, run_id, rules_hash, data_as_of, pool_hash, pool_count, counts_json):
        with self._conn:
            self._conn.execute(
                "INSERT INTO universe_audit (run_id, rules_hash, data_as_of, pool_hash, pool_count, counts_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (run_id, rules_hash, data_as_of, pool_hash, pool_count, counts_json, self._clock()),
            )

    @_wrap_sqlite
    def write_universe_pool(self, run_id, pool) -> None:
        with self._conn:
            self._conn.executemany(
                "INSERT INTO universe_pool (run_id, market, code) VALUES (?, ?, ?)",
                [(run_id, market, code) for market, code in pool],
            )

    @_wrap_sqlite
    def write_audit(self, actor, action, target, detail_json) -> int:
        """v3.2（C-v3.2-1）：返回新行自增 id（cursor.lastrowid）。"""
        with self._conn:
            cur = self._conn.execute(
                "INSERT INTO audit_log (ts, actor, action, target, detail_json) VALUES (?, ?, ?, ?, ?)",
                (self._clock(), actor, action, target, detail_json),
            )
        return cur.lastrowid

    # ---- 回测（第4单设计 v2.2 §3.9~§3.10）----

    @_wrap_sqlite
    def allocate_bt_id(self, start: str, end: str) -> str:
        """Q8：BEGIN IMMEDIATE 内 seq = MAX(seq)+1 占位；只增不回填、允许缺口。bt_seq 无状态/租约列。"""
        scope = f"{start}:{end}"
        conn = sqlite3.connect(self.db_path, timeout=3.0)
        try:
            try:
                conn.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as e:
                if "locked" in str(e).lower():
                    raise EnvError(f"lock_timeout: {e}")
                raise
            try:
                seq = (conn.execute("SELECT MAX(seq) FROM bt_seq WHERE scope=?", (scope,)).fetchone()[0] or 0) + 1
                conn.execute("INSERT INTO bt_seq (scope, seq) VALUES (?, ?)", (scope, seq))
                conn.execute("COMMIT")
                return f"bt-{start}-{end}-{seq:04d}"
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    @_wrap_sqlite
    def write_backtest_bundle(self, run, days, trades, metric):
        """§3.10：bt_run / bt_day / bt_trade / bt_metric 单事务写入，任一失败整批回滚。

        run: bt_run 各列的 dict；days / trades: 引擎产出的行对象；metric: compute_metrics 的 dict（不含 bt_id）。
        """
        bt_id = run["bt_id"]
        days = list(days)   # 门禁 N2：校验循环 + executemany 双消费，生成器入参会静默蒸发
        # 门禁 P29：bt_run/bt_day 的 degraded_reasons_json 与 sig 路径同规（C-v3.2-10），
        # 进事务前校验，非法不再可能落库。
        self._validate_degraded_reasons_json(run["degraded_reasons_json"])
        for d in days:
            self._validate_degraded_reasons_json(d.degraded_reasons_json)
        with self._conn:
            self._conn.execute(
                "INSERT INTO bt_run (bt_id, code_version, bt_params_hash, combo_id, combo_hash, "
                "bt_universe_agg_hash, limit_rules_hash, cost_profile_hash, data_as_of, start_date, "
                "end_date, status, degraded_reasons_json, cost_complete, capital_initial_cents, "
                "capital_final_cents, started_at, finished_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                tuple(run[k] for k in (
                    "bt_id", "code_version", "bt_params_hash", "combo_id", "combo_hash",
                    "bt_universe_agg_hash", "limit_rules_hash", "cost_profile_hash", "data_as_of",
                    "start_date", "end_date", "status", "degraded_reasons_json", "cost_complete",
                    "capital_initial_cents", "capital_final_cents", "started_at", "finished_at")),
            )
            cols = ("date", "cash_cents", "market_value_cents", "equity_cents", "n_positions", "n_signals",
                    "n_orders", "n_fills", "n_rejected", "n_signals_dup", "phase", "gate_blocked",
                    "inputs_hash", "degraded_reasons_json")
            self._conn.executemany(
                f"INSERT INTO bt_day (bt_id, {', '.join(cols)}) VALUES ({', '.join('?' * (len(cols) + 1))})",
                [(bt_id,) + tuple(getattr(r, c) for c in cols) for r in days],
            )
            tcols = ("trade_id", "market", "code", "side", "signal_date", "exec_date", "qty", "price",
                     "amount_cents", "commission_cents", "stamp_tax_cents", "transfer_fee_cents",
                     "slippage_cents", "exit_reason", "status", "reject_reason", "score",
                     "signal_inputs_hash")
            self._conn.executemany(
                f"INSERT INTO bt_trade (bt_id, {', '.join(tcols)}) VALUES "
                f"({', '.join('?' * (len(tcols) + 1))})",
                [(bt_id,) + tuple(getattr(t, c) for c in tcols) for t in trades],
            )
            # 门禁 P9：与 bt_run/bt_day/bt_trade 同法固定列元组——列名不再从 dict
            # 顺序插值（顺序不稳定 + 注入面），缺键直接 KeyError 暴露而非静默少列。
            mcols = ("n_days", "n_orders", "n_fills", "n_rejected", "n_closed",
                     "total_return_pct", "annualized_return_pct", "max_drawdown_pct",
                     "max_dd_peak", "max_dd_end", "sharpe_annualized", "win_rate",
                     "avg_win_pct", "avg_loss_pct", "profit_factor", "avg_hold_days",
                     "turnover_total", "total_fee_cents", "by_year_json", "relative_rank_only")
            self._conn.execute(
                f"INSERT INTO bt_metric (bt_id, {', '.join(mcols)}) VALUES "
                f"({', '.join('?' * (len(mcols) + 1))})",
                (bt_id,) + tuple(metric[k] for k in mcols),
            )

    # ---- 调度器辅助（seq 分配 / gate 读 phase / 孤儿清理，详设 v3.2.6 §6.1）----

    @_wrap_sqlite
    def allocate_run_id(self, as_of: str) -> str:
        """§6.1 步骤 3.3 / §6.3：BEGIN IMMEDIATE + 3000ms 超时 + run_seq 占位持久化。

        seq = max(run_seq.seq, 同 as_of 的 sig_run 序号) + 1；在同一 BEGIN IMMEDIATE 事务内
        INSERT INTO run_seq(as_of, seq) 占位（避免两个并发 run 同 as_of 拿同一 seq）。
        冲突（IntegrityError）重试；锁冲突（database is locked）→ 等 3000ms 仍超时 →
        EnvError(2) lock_timeout。允许 seq 缺口（cleanup_orphans 不清 run_seq）。
        """
        conn = sqlite3.connect(self.db_path, timeout=3.0)
        try:
            for _ in range(3):
                try:
                    conn.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError as e:
                    if "locked" in str(e).lower():
                        raise EnvError(f"lock_timeout: {e}")
                    raise
                try:
                    rseq = conn.execute(
                        "SELECT MAX(seq) FROM run_seq WHERE as_of=?", (as_of,)
                    ).fetchone()[0]
                    sseq = conn.execute(
                        "SELECT MAX(CAST(substr(run_id, ?) AS INTEGER)) FROM sig_run WHERE run_id LIKE ?",
                        (len(as_of) + 2, as_of + "-%"),
                    ).fetchone()[0]
                    seq = max(rseq or 0, sseq or 0) + 1
                    # C-v3.2.10-1：占位即持租约（state='open' + lease_until），供 cleanup_orphans 活跃判定
                    conn.execute(
                        "INSERT INTO run_seq (as_of, seq, state, lease_until) VALUES (?, ?, 'open', ?)",
                        (as_of, seq, self._lease_until()),
                    )
                    conn.execute("COMMIT")
                    return format_run_id(as_of, seq)
                except sqlite3.IntegrityError:
                    conn.execute("ROLLBACK")
                    continue
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
            raise EnvError(f"lock_timeout: seq 分配冲突重试耗尽（as_of={as_of}）")
        finally:
            conn.close()

    @_wrap_sqlite
    def read_phase(self, run_id: str, date: str) -> str:
        """§5 gate 读表：SELECT phase FROM sig_phase WHERE run_id=? AND date=?。

        无 sig_phase 行 → EnvError(2) gate_phase_missing（不是静默阻断，C-v3.2.4-2）。
        """
        row = self._conn.execute(
            "SELECT phase FROM sig_phase WHERE run_id=? AND date=?", (run_id, date)
        ).fetchone()
        if row is None:
            raise EnvError(f"gate_phase_missing: sig_phase 无 run_id={run_id} date={date} 的行")
        return row["phase"]

    @_wrap_sqlite
    def cleanup_orphans(self) -> int:
        """§6.1 步骤 0：清理「有 sig_phase / module_run 但无 sig_run」且**不在跑**的孤儿行，返回删除行数。

        C-v3.2.10-1（门禁 high）：本 run 在 3.5 先落 sig_phase/module_run、5 才写 sig_run，
        并发 run 到步骤 0 时不能把在跑 run 的行当孤儿删。活跃判定 = run_seq 租约：
          - run_id 在 sig_run → 已完成，不删；
          - run_id 在 run_seq 且 state='open' 且 lease_until > now → 在跑，不删；
          - 其余（无 sig_run 且无有效租约：0004 期旧占位 / 租约已过期的硬崩溃 / 手工预造）→ 删。
        同时把已过期（lease_until <= now）或 run_id 已落 sig_run 的 open 租约置 closed。
        """
        now = self._clock()
        # 门禁提示（medium）：活跃租约快照与 DELETE 必须在同一事务快照内。Python sqlite3 默认 legacy
        # 事务模式下 `with conn:` 不会在 SELECT 前 BEGIN（首条 DELETE 才隐式开事务），并发 run 在
        # SELECT 之后、DELETE 之前拿租约并写行就会漏判——显式 BEGIN IMMEDIATE 把读+写封成原子块。
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            active = {
                format_run_id(r["as_of"], r["seq"])
                for r in self._conn.execute(
                    "SELECT as_of, seq FROM run_seq WHERE state='open' AND lease_until > ?", (now,)
                )
            }
            placeholders = ",".join("?" for _ in active) or "''"
            n1 = self._conn.execute(
                "DELETE FROM sig_phase WHERE run_id NOT IN (SELECT run_id FROM sig_run) "
                f"AND run_id NOT IN ({placeholders})",
                tuple(active),
            ).rowcount
            n2 = self._conn.execute(
                "DELETE FROM module_run WHERE run_id NOT IN (SELECT run_id FROM sig_run) "
                f"AND run_id NOT IN ({placeholders})",
                tuple(active),
            ).rowcount
            for r in self._conn.execute("SELECT as_of, seq, lease_until FROM run_seq WHERE state='open'").fetchall():
                rid = format_run_id(r["as_of"], r["seq"])
                finished = self._conn.execute("SELECT 1 FROM sig_run WHERE run_id=?", (rid,)).fetchone()
                if finished or (r["lease_until"] is not None and r["lease_until"] <= now):
                    self._close_lease(self._conn, rid, r["as_of"])
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        return n1 + n2

    def _lease_until(self) -> str:
        """租约到期时刻 = 当前时钟 + lease_seconds（ISO8601 UTC，字符串可比）。"""
        from datetime import datetime, timedelta, timezone
        now = self._clock()
        try:
            base = datetime.fromisoformat(now)
        except (TypeError, ValueError) as e:
            raise EnvError(f"clock_unparseable: 时钟返回非 ISO8601 字符串 {now!r}: {e}") from e
        if base.tzinfo is None:
            base = base.replace(tzinfo=timezone.utc)
        return (base + timedelta(seconds=self._lease_seconds)).isoformat()

    @_wrap_sqlite
    def abandon_run(self, run_id: str, as_of: str) -> int:
        """C-v3.2.10-1：run 在 3.5 之后、5 落库之前失败时调用——立即删除本 run 的 sig_phase/module_run
        行并关闭租约（不等租约过期）。返回删除行数。sig_run 已存在时不删（已完成）。
        """
        with self._conn:
            if self._conn.execute("SELECT 1 FROM sig_run WHERE run_id=?", (run_id,)).fetchone():
                self._close_lease(self._conn, run_id, as_of)
                return 0
            n1 = self._conn.execute("DELETE FROM sig_phase WHERE run_id=?", (run_id,)).rowcount
            n2 = self._conn.execute("DELETE FROM module_run WHERE run_id=?", (run_id,)).rowcount
            self._close_lease(self._conn, run_id, as_of)
        return n1 + n2
