"""AnalyticsStore：analytics.db 唯一写者（详设 v3.1 §3.5 / §8）。"""

import hashlib
import json
import os
import sqlite3

from .errors import DataError, EnvError
from .signal import validate_signal

_MIGRATIONS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "migrations")


def canonical_json(obj) -> str:
    """键按字典序排序、紧凑 JSON（无多余空白，ensure_ascii=True 统一）。"""
    return json.dumps(obj, sort_keys=True, ensure_ascii=True, separators=(",", ":"))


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


def _system_clock() -> str:
    # 基础设施唯一取时点：schema_history.ts / universe_audit.created_at / audit_log.ts
    # 均属 §6.3 显式排除的运行标识/时间戳列，与模块确定性无关。
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


class AnalyticsStore:
    """analytics.db 唯一写者。__init__ 自动套用 migrations（幂等）。"""

    def __init__(self, db_path: str, clock=None):
        self.db_path = db_path
        self._clock = clock if clock is not None else _system_clock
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

    def apply_migrations(self):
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
            if "no such table" not in str(exc).lower():
                raise
            return False

    # ---- 写方法（单事务，失败 rollback）----

    def write_run(self, run_id, code_version, run_params_hash, combo_hash,
                  universe_hash, limit_rules_hash, data_as_of, config_hash,
                  status, degraded_reasons_json, started_at, finished_at):
        with self._conn:
            self._conn.execute(
                "INSERT INTO sig_run (run_id, code_version, run_params_hash, combo_hash, "
                "universe_hash, limit_rules_hash, data_as_of, config_hash, status, "
                "degraded_reasons_json, started_at, finished_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (run_id, code_version, run_params_hash, combo_hash, universe_hash,
                 limit_rules_hash, data_as_of, config_hash, status,
                 degraded_reasons_json, started_at, finished_at),
            )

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
                     json.dumps(s.tags),
                     s.as_of, s.inputs_hash,
                     json.dumps(s.trace) if s.trace is not None else None)
                    for s in sigs
                ],
            )

    def write_phase(self, run_id, date, phase, inputs_hash, thresholds_json):
        with self._conn:
            self._conn.execute(
                "INSERT INTO sig_phase (run_id, date, phase, inputs_hash, thresholds_json) "
                "VALUES (?, ?, ?, ?, ?)",
                (run_id, date, phase, inputs_hash, thresholds_json),
            )

    def write_module_run(self, run_id, module_id, status, cost_ms, min_freq, used_freq, partial):
        with self._conn:
            self._conn.execute(
                "INSERT INTO module_run (run_id, module_id, status, cost_ms, min_freq, used_freq, partial) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (run_id, module_id, status, cost_ms, min_freq, used_freq, int(partial)),
            )

    def write_combo(self, run_id, combo_id, market, code, date, direction, score, confidence, trace_json):
        with self._conn:
            self._conn.execute(
                "INSERT INTO sig_combo (run_id, combo_id, market, code, date, direction, score, confidence, trace_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (run_id, combo_id, market, code, date, direction, score, confidence, trace_json),
            )

    def write_universe_audit(self, run_id, rules_hash, data_as_of, pool_hash, pool_count, counts_json):
        with self._conn:
            self._conn.execute(
                "INSERT INTO universe_audit (run_id, rules_hash, data_as_of, pool_hash, pool_count, counts_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (run_id, rules_hash, data_as_of, pool_hash, pool_count, counts_json, self._clock()),
            )

    def write_universe_pool(self, run_id, pool) -> None:
        with self._conn:
            self._conn.executemany(
                "INSERT INTO universe_pool (run_id, market, code) VALUES (?, ?, ?)",
                [(run_id, market, code) for market, code in pool],
            )

    def write_audit(self, actor, action, target, detail_json):
        with self._conn:
            self._conn.execute(
                "INSERT INTO audit_log (ts, actor, action, target, detail_json) VALUES (?, ?, ?, ?, ?)",
                (self._clock(), actor, action, target, detail_json),
            )
