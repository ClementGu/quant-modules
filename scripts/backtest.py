#!/usr/bin/env python3
"""回测 CLI（第4单设计 v2.2 §3.8）。跑完把四表写入 analytics.db；不直接发群。

退出码：0 跑完（含 degraded、cost_complete=false）；1 DQ-1 不过 / bar 价 NULL / 配置数值非法 /
combo_inputs_source_missing / 状态非法；2 库缺 / 配置缺或类型错 / 区间非法 / 日历空区间无交易日 /
bt_st_history_unavailable / limit_rules 缺失 / code_version 取不到 / cost 包或费率配置缺失。
"""
import argparse
import hashlib
import json
import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

from core.analytics import AnalyticsStore          # noqa: E402
from core.backtest.config import load_backtest_config  # noqa: E402
from core.backtest.engine import FeeModel, run_backtest  # noqa: E402
from core.backtest.metrics import compute_metrics  # noqa: E402
from core.context import SqliteMarketReader, system_now  # noqa: E402
from core.errors import ExitCode, QuantError  # noqa: E402
from core.limit_rules import load_limit_rules, limit_rules_hash  # noqa: E402
from core.pipeline import PipelineConfig, discover_modules, load_combos  # noqa: E402
from core.signal import canonical_json  # noqa: E402
from selector.config import load_config as load_selector_config  # noqa: E402

RANK_ONLY_LINE = "仅相对排序：cost_complete=false，不报绝对收益"


def _code_version(explicit):
    import subprocess

    if explicit:
        sha = explicit.strip()
    else:
        try:
            sha = subprocess.run(["git", "-C", REPO_ROOT, "rev-parse", "HEAD"], capture_output=True,
                                 text=True, check=True).stdout.strip()
        except (OSError, subprocess.CalledProcessError) as e:
            raise QuantError(f"code_version_unavailable: {e}", ExitCode.ENV)
    if len(sha) != 40 or any(c not in "0123456789abcdef" for c in sha.lower()):
        raise QuantError(f"code_version_unavailable: git HEAD 非 40 位 sha（{sha!r}）", ExitCode.ENV)
    return sha


def _probe_limit_rules(market_db, explicit):
    """与 run.py §9 同法：显式指定，否则从 market.db 逐级向上找含 migrations/ 的仓库根。"""
    if explicit:
        if not os.path.isfile(explicit):
            raise QuantError(f"limit_rules.yaml 缺失: {explicit}", ExitCode.ENV)
        return explicit
    d = os.path.dirname(os.path.abspath(market_db))
    while True:
        if os.path.isdir(os.path.join(d, "migrations")):
            p = os.path.join(d, "rules", "limit_rules.yaml")
            if os.path.isfile(p):
                return p
            raise QuantError(f"limit_rules.yaml 缺失: {p}", ExitCode.ENV)
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    raise QuantError("repo_root_not_found: 无法从 market.db 逐级向上定位含 migrations/ 的仓库根", ExitCode.ENV)


def build_fee_model(cost_dir):
    """用 cost 包装配费用模型：按执行日选 effective_from ≤ 执行日的最新一版费率配置。

    返回 (FeeModel, 各版配置哈希的汇总)。cost 包不在本分支或目录缺失 → EnvError(2)。
    """
    try:
        from cost.model import compute_fees
        from cost.profile import cost_complete, load_profiles, select_profile
    except ImportError as e:
        raise QuantError(f"cost_package_unavailable: {e}", ExitCode.ENV)
    try:
        profiles = load_profiles(cost_dir)
    except OSError as e:
        raise QuantError(f"cost_profile_missing:{cost_dir}: {e}", ExitCode.ENV)

    def fees_fn(qty, price, side, exec_date):
        _, _, data, sha = select_profile(profiles, exec_date)
        used.add(sha)
        out = compute_fees(qty, price, side, data)
        out["profile_hash"] = sha
        return out

    # 门禁 P34：complete 不再按目录全版本聚合（2008/2023 滑点 none 会误伤完整版窗口）——
    # 由 window_complete() 按本窗口实际命中版本计算。
    used: set = set()
    # 门禁 P16：不再预聚合「全版本哈希」（无消费方且易被误当答案）——
    # cost_profile_hash 一律由 _window_cost_hash 按本窗口实际命中版本计算。
    def window_complete(days):
        """窗口实际命中版本的完整性：有成交用 fees_fn 记录集；零成交按窗口端点日选择。"""
        by_sha = {sha: data for _, _, data, sha in profiles}
        if used:
            return all(cost_complete(by_sha[h]) for h in used)
        if days:
            return all(cost_complete(select_profile(profiles, d)[2]) for d in {days[0], days[-1]})
        return all(cost_complete(p[2]) for p in profiles)   # 无窗口信息才退全聚合

    # 门禁23#10（low，L10）：complete 字段删除——引擎从不读取，完整性唯一口径是
    # window_complete()（P34 决策）；构造期硬编 True 是误导性死状态。
    return (FeeModel(fees_fn), profiles), window_complete


def _window_cost_hash(result, profiles, args):
    from cost.profile import select_profile
    if result.cost_profile_hashes:
        hs = sorted(set(result.cost_profile_hashes))
        return hs[0] if len(hs) == 1 else hashlib.sha256("\n".join(hs).encode("utf-8")).hexdigest()
    days = sorted(result.rules_hash_by_date) or [args.start, args.end]
    hs = sorted({select_profile(profiles, d)[3] for d in days})
    return hs[0] if len(hs) == 1 else hashlib.sha256("\n".join(hs).encode("utf-8")).hexdigest()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="quant-modules 回测")
    parser.add_argument("--market-db", required=True, help="market.db 绝对路径")
    parser.add_argument("--analytics-db", required=True, help="analytics.db 绝对路径")
    parser.add_argument("--config", required=True, help="backtest.yaml 路径")
    parser.add_argument("--start", required=True, help="回测起始日 YYYY-MM-DD")
    parser.add_argument("--end", required=True, help="回测结束日 YYYY-MM-DD")
    parser.add_argument("--combo-dir", default=os.path.join(REPO_ROOT, "combos"), help="combo yaml 目录")
    parser.add_argument("--limit-rules", default=None, help="limit_rules.yaml 路径（缺省按 §9 探测）")
    parser.add_argument("--code-version", default=None, help="code_version（缺省 = git rev-parse HEAD）")
    parser.add_argument("--verbose", action="store_true", help="人读多行输出")
    args = parser.parse_args(argv)

    market = store = None
    try:
        if sys.version_info < (3, 11):
            raise QuantError("python_too_old: 需要 Python >= 3.11", ExitCode.ENV)
        started_at = system_now()
        code_version = _code_version(args.code_version)
        cfg = load_backtest_config(args.config, REPO_ROOT)
        limit_rules_path = _probe_limit_rules(args.market_db, args.limit_rules)
        with open(limit_rules_path, "rb") as f:
            lr_hash = limit_rules_hash(f.read())
        rules = load_limit_rules(limit_rules_path)["rules"]
        sel_cfg = load_selector_config(cfg.selector_config)
        mods = discover_modules(REPO_ROOT)
        sentiment_cfg = mods.pop("sentiment", None)
        if sentiment_cfg is None:
            raise QuantError("modules/sentiment/module.yaml 缺失", ExitCode.ENV)
        combos, combo_hash = load_combos(args.combo_dir)
        if not any(c["combo_id"] == cfg.combo_id for c in combos):
            raise QuantError(f"bt_combo_not_found: {cfg.combo_id}", ExitCode.ENV)
        pipe_cfg = PipelineConfig(
            selector_cfg=sel_cfg, modules=mods, sentiment_cfg=sentiment_cfg,
            combos=combos, combo_hash=combo_hash,
            limit_pct_by_board=rules, limit_rules_hash=lr_hash,
        )
        max_warmup = max([m.warmup_days for m in mods.values()] + [sentiment_cfg.warmup_days])
        (fee_model, cost_profiles), cost_window_complete = build_fee_model(cfg.cost_profile)

        market = SqliteMarketReader(args.market_db)
        store = AnalyticsStore(args.analytics_db)
        bt_id = store.allocate_bt_id(args.start, args.end)
        result = run_backtest(market, bt_id, cfg, pipe_cfg, sel_cfg, args.start, args.end, fee_model, max_warmup)
        win_complete = cost_window_complete(sorted(result.rules_hash_by_date) or [args.start, args.end])
        metric = compute_metrics(result.days, result.trades, cfg.capital_initial_cents, win_complete)
        agg = hashlib.sha256(
            "".join(d + ":" + result.rules_hash_by_date[d] + "\n" for d in sorted(result.rules_hash_by_date))
            .encode("utf-8")).hexdigest()
        degraded = canonical_json(result.degraded_reasons)
        final = result.days[-1].equity_cents if result.days else cfg.capital_initial_cents
        store.write_backtest_bundle(
            {
                "bt_id": bt_id, "code_version": code_version, "bt_params_hash": cfg.params_hash,
                "combo_id": cfg.combo_id, "combo_hash": combo_hash, "bt_universe_agg_hash": agg,
                "limit_rules_hash": lr_hash,
                # 设计 §7：单份配置 = sha256(文件原始字节)；区间内用到多份时对各自哈希拼接再取哈希
                # 设计 §7：单份配置 = sha256(文件原始字节)；区间多份时对各自哈希拼接再取哈希。
                # 零成交窗口不再回退「全版本聚合」（审计失真——V25 多版下会把未用版本记进去），
                # 改为本窗口逐日 select_profile 实际会用的版本集合。
                "cost_profile_hash": _window_cost_hash(result, cost_profiles, args),
                "data_as_of": market.data_as_of, "start_date": args.start, "end_date": args.end,
                "status": "degraded" if result.degraded_reasons else "ok",
                "degraded_reasons_json": degraded, "cost_complete": int(win_complete),
                "capital_initial_cents": cfg.capital_initial_cents, "capital_final_cents": final,
                "started_at": started_at, "finished_at": system_now(),
            },
            result.days, result.trades, metric,
        )
        out = {
            "bt_id": bt_id, "start": args.start, "end": args.end, "n_days": metric["n_days"],
            "status": "degraded" if result.degraded_reasons else "ok",
            "cost_complete": win_complete, "relative_rank_only": metric["relative_rank_only"],
            "capital_initial_cents": cfg.capital_initial_cents, "capital_final_cents": final,
            "total_return_pct": metric["total_return_pct"], "max_drawdown_pct": metric["max_drawdown_pct"],
            "n_closed": metric["n_closed"], "win_rate": metric["win_rate"],
            "degraded_reasons": result.degraded_reasons,
            "combo": {"combo_id": cfg.combo_id,
                      "n_signals": sum(r.n_signals for r in result.days),
                      "n_gate_blocked_days": sum(r.gate_blocked for r in result.days)},
        }
        if metric["relative_rank_only"]:
            print(RANK_ONLY_LINE)
        print(json.dumps(out, ensure_ascii=False, indent=2 if args.verbose else None,
                         separators=None if args.verbose else (",", ":")))
        return 0
    except QuantError as e:
        print(f"{'环境不足' if int(e.code) == ExitCode.ENV else '数据问题'}: {e}", file=sys.stderr)
        return int(e.code)
    except Exception as e:
        print(f"环境不足: {e}", file=sys.stderr)
        return 2
    finally:
        if market is not None:
            market.close()
        if store is not None:
            store.close()


if __name__ == "__main__":
    sys.exit(main())
