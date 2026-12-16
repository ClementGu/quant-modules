"""run.py 调度器（详设 v3.2.6 §6 / 协议 v2.8 §11）。七参数 CLI，无环境变量。"""

import argparse
import hashlib
import importlib
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import AnalyticsStore, DataError, EnvError, ExitCode, QuantError, SqliteMarketReader
from core.analytics import compute_run_params_hash
from core.context import Ctx, system_now
from core.limit_rules import load_limit_rules, limit_rules_hash
from core.module import load_module_yaml
from core.signal import canonical_json, module_params_hash
from combos.dsl import run_combo
from selector.config import canonical_yaml as selector_canonical_yaml
from selector.config import load_config as load_selector_config
from selector.engine import apply_selector

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VALID_BOARDS = {"main", "gem", "star", "bse"}


class _FallbackCalendarReader:
    """trade_calendar 空时的降级日历代理：trading_days 回退到 daily_kline 实际日期（§6.2/§7.3）。"""

    def __init__(self, market, fallback_days):
        self._market = market
        self._fallback = list(fallback_days)

    def __getattr__(self, name):
        return getattr(self._market, name)

    def trading_days(self, start, end, as_of=None):
        days = self._market.trading_days(start, end, as_of=as_of)
        if days:
            return days
        cap = self._market.data_as_of if as_of is None else as_of
        return [d for d in self._fallback if start <= d <= end and d <= cap]


def _code_version() -> str:
    """code_version = git rev-parse HEAD 的 40 位 sha；取不到 → EnvError code_version_unavailable。"""
    try:
        out = subprocess.run(
            ["git", "-C", REPO_ROOT, "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True,
        )
    except (FileNotFoundError, subprocess.CalledProcessError) as e:
        raise EnvError(f"code_version_unavailable: {e}")
    sha = out.stdout.strip()
    if not sha or len(sha) != 40:
        raise EnvError(f"code_version_unavailable: git HEAD 非 40 位 sha（{sha!r}）")
    return sha


def _probe_limit_rules(market_db, explicit):
    """§9：--limit-rules 显式指定，否则从 market.db 逐级向上找含 migrations/ 的仓库根 R。"""
    if explicit:
        if not os.path.isfile(explicit):
            raise EnvError(f"limit_rules.yaml 缺失: {explicit}")
        return explicit
    d = os.path.dirname(os.path.abspath(market_db))
    while True:
        if os.path.isdir(os.path.join(d, "migrations")):
            p = os.path.join(d, "rules", "limit_rules.yaml")
            if os.path.isfile(p):
                return p
            raise EnvError(f"limit_rules.yaml 缺失: {p}")
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    raise EnvError("repo_root_not_found: 无法从 market.db 逐级向上定位含 migrations/ 的仓库根")


def _dq(market, run_date, as_of):
    """§6.2 DQ 前置：DQ-1/2/3 不过 → DataError(1)。"""
    # 门禁提示：DQ-1 同样受 --as-of PIT 封顶（与 DQ-2/3 及后续所有读取一致），否则 as_of<run_date 时
    # 统计的是 PIT 之外的 bar
    rows = market.cross_section(run_date, ["market", "code"], as_of=as_of)
    distinct = len({r["code"] for r in rows})
    if distinct < 3000:
        raise DataError(f"DQ-1 失败: 当日 bar 数 {distinct} < 3000")
    attrs = market.universe_attributes(as_of=as_of)
    total = len(attrs)
    if total == 0:
        raise EnvError("universe_attributes 返回 0 行（数据源空）")
    non_null = sum(1 for a in attrs if a.board is not None)
    if non_null / total < 0.99:
        raise DataError(f"DQ-2 失败: board 非空占比 {non_null / total:.4f} < 0.99")
    valid = sum(1 for a in attrs if a.board in VALID_BOARDS)
    if valid / total != 1.0:
        raise DataError(f"DQ-3 失败: board 合法占比 {valid / total:.4f} != 1.0")


def _discover_modules():
    mods = {}
    base = os.path.join(REPO_ROOT, "modules")
    for name in sorted(os.listdir(base)):
        yaml_path = os.path.join(base, name, "module.yaml")
        if os.path.isfile(yaml_path):
            mods[name] = load_module_yaml(yaml_path)
    return mods


def _run_module(cfg, ctx):
    mod = importlib.import_module(f"modules.{cfg.id}.impl")
    cls = getattr(mod, "Module")
    instance = cls(cfg)
    t0 = time.perf_counter()
    result = instance.run(ctx)
    cost_ms = int((time.perf_counter() - t0) * 1000)
    return result, cost_ms


def _load_combos(combo_dir):
    import yaml
    if not os.path.isdir(combo_dir):
        raise EnvError(f"combo 目录缺失: {combo_dir}")
    combos = []
    for fname in sorted(os.listdir(combo_dir)):
        if not fname.endswith(".yaml"):
            continue
        path = os.path.join(combo_dir, fname)
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
        if not isinstance(data, dict) or "combo_id" not in data:
            raise EnvError(f"combo 配置非法: {path}")
        combos.append(data)
    return combos


def _combo_hash(combo_dir):
    raw = []
    for fname in sorted(os.listdir(combo_dir)):
        if fname.endswith(".yaml"):
            with open(os.path.join(combo_dir, fname), "rb") as f:
                raw.append(f.read())
    return hashlib.sha256(b"".join(raw)).hexdigest()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="quant-modules 调度器")
    parser.add_argument("--market-db", required=True, help="market.db 绝对路径")
    parser.add_argument("--analytics-db", required=True, help="analytics.db 绝对路径")
    parser.add_argument("--date", required=True, help="运行日 YYYY-MM-DD")
    parser.add_argument("--as-of", default=None, help="PIT 截止日（默认 = --date）")
    parser.add_argument("--selector-config", default=os.path.join(REPO_ROOT, "selector", "universe.yaml"),
                        help="筛选配置（回溯显式传 universe.backtest.yaml）")
    parser.add_argument("--combo-dir", default=os.path.join(REPO_ROOT, "combos"), help="combo yaml 目录")
    parser.add_argument("--limit-rules", default=None, help="limit_rules.yaml 路径（缺省按 §9 探测）")
    parser.add_argument("--code-version", default=None, help="code_version（缺省 = git rev-parse HEAD）")
    parser.add_argument("--verbose", action="store_true", help="人读多行输出")
    args = parser.parse_args(argv)

    try:
        if sys.version_info < (3, 11):
            raise EnvError("python_too_old: 需要 Python >= 3.11")
        run_date = args.date
        as_of = args.as_of if args.as_of else run_date
        started_at = system_now()

        code_version = (args.code_version or _code_version()).strip()
        if not code_version:
            raise EnvError("code_version_unavailable: code_version 为空")
        limit_rules_path = _probe_limit_rules(args.market_db, args.limit_rules)
        with open(limit_rules_path, "rb") as f:
            limit_rules_bytes = f.read()
        rules_data = load_limit_rules(limit_rules_path)
        rules = rules_data["rules"]
        lr_hash = limit_rules_hash(limit_rules_bytes)

        market = SqliteMarketReader(args.market_db)
        try:
            # 门禁提示：AnalyticsStore 构造失败（库不可打开/迁移失败）时，已打开的 market 也必须关闭
            store = AnalyticsStore(args.analytics_db)
        except Exception:
            market.close()
            raise
        try:
            # 0. 启动清孤儿 + audit_log orphan_cleanup
            n_orphan = store.cleanup_orphans()
            if n_orphan:
                store.write_audit("run", "orphan_cleanup", "sig_phase/module_run",
                                  canonical_json({"rows": n_orphan}))

            # 2. DQ 前置
            _dq(market, run_date, as_of)

            # 日历空 → 降级（不 exit 2；用 daily_kline 日期作降级日历）
            cal_days = market.trading_days("0000-00-00", "9999-99-99", as_of=as_of)
            if not cal_days:
                fb = market.daily_dates("0000-00-00", "9999-99-99", as_of=as_of)
                market = _FallbackCalendarReader(market, fb)

            ctx = Ctx(
                date=run_date, as_of=as_of, freq="1d", clock=system_now(),
                market=market, universe=[], params={"limit_pct_by_board": rules},
                logger=None, cache=None,
            )

            # 3. 筛选
            sel_cfg = load_selector_config(args.selector_config)
            if not cal_days:
                ctx.mark_degraded("calendar_missing")
            result = apply_selector(ctx, sel_cfg)
            ctx.universe = result.pool

            # 3.3 分配 run_id（在 sentiment 之前；run_id 前缀 = resolved as_of）
            run_id = store.allocate_run_id(as_of)

            mods = _discover_modules()
            sentiment_cfg = mods.pop("sentiment", None)
            if sentiment_cfg is None:
                raise EnvError("modules/sentiment/module.yaml 缺失")

            # 3.5 ~ 5：sig_phase/module_run 已提交而 sig_run 未落的窗口——任一失败立即 abandon
            # （删本 run 的 3.5 行 + 关租约），不等租约过期；清理失败不掩盖原异常（C-v3.2.10-1）。
            try:
                return _run_tail(
                    args, store, market, ctx, run_id, run_date, as_of, started_at, code_version,
                    lr_hash, sel_cfg, result, mods, sentiment_cfg,
                )
            except Exception:
                # 门禁提示：不只 QuantError——模块实现 ImportError/AttributeError、YAML 解析错等
                # 非 QuantError 同样发生在 3.5 行已提交之后，残留行必须同样 abandon；原异常原样上抛
                try:
                    store.abandon_run(run_id, as_of)
                except Exception:
                    pass  # 租约过期路径兜底，不掩盖原异常
                raise
        finally:
            market.close()
            store.close()
    except QuantError as e:
        print(f"{'环境不足' if int(e.code) == ExitCode.ENV else '数据问题'}: {e}", file=sys.stderr)
        return int(e.code)
    except Exception as e:
        print(f"环境不足: {e}", file=sys.stderr)
        return 2


def _run_tail(args, store, market, ctx, run_id, run_date, as_of, started_at,
              code_version, lr_hash, sel_cfg, result, mods, sentiment_cfg) -> int:
    """§6.1 步骤 3.5 ~ 6。拆出以便 main 用 try/except 在失败时 abandon_run（C-v3.2.10-1）。"""
    # 3.5 sentiment 独立事务
    s_res, s_cost = _run_module(sentiment_cfg, ctx)
    store.write_phase(run_id, run_date, s_res.phase, s_res.inputs_hash, s_res.thresholds_json)
    store.write_module_run(run_id, "sentiment", "ok", s_cost, "1d", "1d", 0)

    # 4. 其余模块
    module_signals = {}
    module_runs = []
    for module_id, cfg in sorted(mods.items()):
        sigs, cost = _run_module(cfg, ctx)
        module_signals[module_id] = sigs
        module_runs.append((module_id, "ok", cost, "1d", "1d", 0))
    # series 算子需要 runners + ctx（子 Ctx 由 DSL 构造），否则 series 节点永不可达（门禁提示）
    runners = {
        module_id: (lambda c, _cfg=cfg: _run_module(_cfg, c)[0])
        for module_id, cfg in mods.items()
    }

    # 4b. combos
    combos = _load_combos(args.combo_dir)
    combo_rows = []
    combo_summary = []
    for combo in combos:
        gate_cfg = combo.get("gate")
        phase = None
        if gate_cfg:
            phase = store.read_phase(run_id, run_date)
        combo_signals = run_combo(combo, module_signals, phase=phase, runners=runners, ctx=ctx)
        # C-v3.2.9-2：gate 阻断是正常业务判定（非 degraded、非错误）——该 combo
        # sig_combo 落 0 行 + audit_log 记 combo_gate_blocked + stdout combos[].gate_blocked=true。
        gate_blocked = bool(gate_cfg) and phase not in gate_cfg.get("allow", [])
        for s in combo_signals:
            combo_rows.append((
                combo["combo_id"], s.market, s.code, s.date, s.direction,
                s.score, s.confidence, canonical_json(s.trace or []),
            ))
        if gate_blocked:
            # audit_log 现表结构（0002 后）PK 为自增代理键 id，多 combo 同 tick 阻断
            # 各自落独立行、互不撞 PK（旧 (ts,actor,action) 复合主键才会撞）。
            store.write_audit(
                "run", "combo_gate_blocked", combo["combo_id"],
                canonical_json({
                    "combo_id": combo["combo_id"],
                    "phase": phase,
                    "allow": gate_cfg.get("allow", []),
                }),
            )
        combo_summary.append({
            "combo_id": combo["combo_id"],
            "top_n": len(combo_signals),
            "phase": phase,
            "gate_blocked": gate_blocked,
        })

    all_signals = [s for v in module_signals.values() for s in v]
    module_hashes = {m: module_params_hash(cfg.params) for m, cfg in mods.items()}
    module_hashes["sentiment"] = module_params_hash(sentiment_cfg.params)
    combo_hash = _combo_hash(args.combo_dir)
    config_hash = hashlib.sha256(
        selector_canonical_yaml(sel_cfg).encode("utf-8")
    ).hexdigest()
    run_params_hash = compute_run_params_hash(
        module_hashes, combo_hash, market.data_as_of, lr_hash, code_version)
    degraded = sorted(set(ctx.degraded_reasons))
    status = "degraded" if degraded else "ok"

    # 5. 单事务落 sig_run/sig/module_run/sig_combo/universe_audit/universe_pool（任一失败全回滚）
    finished_at = system_now()
    store.write_run_bundle(
        run_id, code_version, run_params_hash, combo_hash, result.rules_hash,
        lr_hash, market.data_as_of, as_of, config_hash, status,
        canonical_json(degraded), started_at, finished_at,
        all_signals, module_runs, combo_rows, result.pool_hash,
        len(result.pool), canonical_json(result.counts), result.pool,
    )

    out = {
        "run_id": run_id,
        "as_of": as_of,
        "data_as_of": market.data_as_of,
        "code_version": code_version,
        "status": status,
        "signal_count": len(all_signals),
        "combos": combo_summary,
        "degraded_reasons": degraded,
    }
    if args.verbose:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(out, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
