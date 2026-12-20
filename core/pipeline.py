"""单内核双模式（第4单设计 v2.2 §2）。

generate_day 是「算一天」的唯一实现：实盘（run.py）与回测（scripts/backtest.py）都只调用它。
本模块只做计算，不写任何库——落库由调用方负责。
"""

import hashlib
import importlib
import time
from dataclasses import dataclass
from typing import Protocol

from combos.dsl import run_combo
from core.context import Ctx
from core.errors import DataError
from core.signal import canonical_json


@dataclass(frozen=True)
class PipelineConfig:
    """一次运行期间不变的配置。"""

    selector_cfg: object                 # selector.config.load_config 的产物
    modules: dict                         # 不含 sentiment 的模块配置 {module_id: ModuleConfig}
    sentiment_cfg: object                 # modules/sentiment/module.yaml
    combos: tuple                         # combo yaml 依次解析后的 tuple（tuple 化保证不可变）
    combo_hash: str                       # sha256(combo yaml 原始字节顺次拼接)
    limit_pct_by_board: dict              # limit_rules.yaml 的 rules
    limit_rules_hash: str


@dataclass(frozen=True)
class DayResult:
    """一天的完整计算结果。combo_rows 每行 9 个元素：write_combo 除 run_id 外的 8 个 + 行级哈希。"""

    date: str
    as_of: str
    phase: str
    phase_inputs_hash: str
    phase_thresholds_json: str
    rules_hash: str
    pool_hash: str
    module_signals: dict                  # 不含 sentiment：{module_id: [Signal]}
    module_runs: tuple                    # (module_id, status, cost_ms, min_freq, used_freq, partial)，sentiment 在首位
    combo_rows: tuple                     # 每行 9 元组，第 9 个为 combo_inputs_hash
    combo_summary: tuple                  # ({combo_id, top_n, phase, gate_blocked}, ...)
    combo_gate_allow: tuple               # 与 combo_summary 对齐：该组合 gate.allow 列表，无 gate 为 None
    degraded_reasons: tuple               # sorted(set(...))
    data_as_of: str


class PhaseSource(Protocol):
    """闸门读取情绪阶段的唯一入口。内核不决定阶段从哪来。"""

    def resolve(self, phase_result) -> str:
        ...


class DirectPhaseSource:
    """回测用：直接返回本次 sentiment 的阶段。"""

    def resolve(self, phase_result) -> str:
        return phase_result.phase


class RunCache(Protocol):
    """回测内的只读缓存，只缓存交易日历。"""

    def trading_days(self, start, end, as_of=None) -> list:
        ...


class TradingDaysCache:
    """RunCache 最小实现：向 MarketReader 拉一次全量日历，之后只做切片。

    等价前提：MarketReader.trading_days 的 as_of 只是日期上限（见 core.context.MarketReader）。
    在此前提下，全量结果按 [start, end] 与上限过滤，与直接调用逐项相同。
    只读、不跨回测持久化、不参与任何哈希；不缓存行情。
    """

    def __init__(self, market):
        self._market = market
        self._days = None

    def trading_days(self, start, end, as_of=None):
        if self._days is None:
            # 门禁21#3(L3)：as_of=None 被 data_as_of 封顶，as_of>data_as_of 的
            # 调用方拿到的天数比直连 reader 少——快照必须无帽取全日历再切片。
            self._days = list(self._market.trading_days("0000-00-00", "9999-99-99", as_of="9999-12-31"))
        cap = as_of if as_of is not None else self._market.data_as_of
        return [d for d in self._days if start <= d <= end and d <= cap]


def discover_modules(repo_root):
    """扫描 modules/<name>/module.yaml，返回 {module_id: ModuleConfig}（含 sentiment）。"""
    import os

    from core.module import load_module_yaml

    mods = {}
    base = os.path.join(repo_root, "modules")
    for name in sorted(os.listdir(base)):
        yaml_path = os.path.join(base, name, "module.yaml")
        if os.path.isfile(yaml_path):
            mods[name] = load_module_yaml(yaml_path)
    return mods


def load_combos(combo_dir):
    """按文件名顺序读取 combo yaml，返回 (tuple(dict), combo_hash)。"""
    import os

    import yaml

    from core.errors import EnvError

    if not os.path.isdir(combo_dir):
        raise EnvError(f"combo 目录缺失: {combo_dir}")
    combos = []
    raw = []
    for fname in sorted(os.listdir(combo_dir)):
        if not fname.endswith(".yaml"):
            continue
        path = os.path.join(combo_dir, fname)
        with open(path, "rb") as f:
            raw.append(f.read())
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
        if not isinstance(data, dict) or "combo_id" not in data:
            raise EnvError(f"combo 配置非法: {path}")
        combos.append(data)
    return tuple(combos), hashlib.sha256(b"".join(raw)).hexdigest()


def run_module(cfg, ctx):
    """跑一个模块，返回 (result, cost_ms)。cost_ms 为墙钟耗时，不参与任何哈希。"""
    mod = importlib.import_module(f"modules.{cfg.id}.impl")
    instance = getattr(mod, "Module")(cfg)
    t0 = time.perf_counter()
    result = instance.run(ctx)
    return result, int((time.perf_counter() - t0) * 1000)


def compute_combo_inputs_hash(rules_hash, pool_hash, sources, date, phase) -> str:
    """行级组合输入哈希（设计 §2.2.1）。

    sha256(canonical_json({rules_hash, pool_hash, sorted(源 Signal.inputs_hash), date, phase}))
    源信号集合为空，或任一源信号的 inputs_hash 为空 → DataError(1) combo_inputs_source_missing，不兜底。
    """
    hashes = [s.inputs_hash for s in sources]
    if not hashes or any(not isinstance(h, str) or not h for h in hashes):
        detail = canonical_json([{
            "market": s.market, "code": s.code, "date": s.date, "module_id": s.module_id,
        } for s in sources])
        raise DataError(f"combo_inputs_source_missing: date={date} 源信号 {len(hashes)} 条 {detail}")
    payload = {
        "rules_hash": rules_hash,
        "pool_hash": pool_hash,
        "inputs_hashes": sorted(set(hashes)),   # 门禁 P32：§2.2.1 是「源信号集合」——多 series 节点重复引用同一源信号时不得把哈希计重（sorted(set) 仍确定性）
        "date": date,
        "phase": phase,
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _combo_raw_sources(combo, module_signals, series_out):
    """该 combo 节点树引用的全部原始信号。

    parallel/union/intersect/weighted 读 module_signals；series 的每一步输出取自 series_out
    （调用方在 run_combo 前后对 recorder 做的切片）。本函数在 run_combo 成功之后调用，
    节点形态此时已通过校验；遇到未知形态不猜，直接报配置错误。
    """
    out = []
    for node in combo.get("nodes") or []:
        op = node["op"]
        if op == "series":
            out.extend(series_out)
        elif op == "weighted":
            for m in node["of"]:
                out.extend(module_signals[m])
        elif op in ("parallel", "union", "intersect"):
            for m in node["of"]:
                out.extend(module_signals[m])
        else:
            raise DataError(f"invalid_combo_config: 未知算子 {op!r}")
    return out


def generate_day(market, date, as_of, cfg: PipelineConfig, selector_result,
                 phase_source: PhaseSource, cache: RunCache | None = None,
                 clock: str = "backtest", degraded_seed=()) -> DayResult:
    """算一天。不写库。

    - clock：Ctx.clock 的取值（实盘传 system_now()；回测用固定串）。
    - degraded_seed：调用方在筛选等前置步骤已标记的降级原因，并入当日结果。
    - 阶段一律经 phase_source 取得：实盘是「写表后回读」，回测是直通。
    """
    ctx = Ctx(
        date=date, as_of=as_of, freq="1d", clock=clock, market=market,
        universe=list(selector_result.pool), params={"limit_pct_by_board": cfg.limit_pct_by_board},
        logger=None, cache=cache,
    )
    for reason in degraded_seed:
        ctx.mark_degraded(reason)

    # 1. sentiment
    phase_result, s_cost = run_module(cfg.sentiment_cfg, ctx)
    phase = phase_source.resolve(phase_result)
    module_runs = [("sentiment", "ok", s_cost, "1d", "1d", 0)]

    # 2. 其余模块
    module_signals = {}
    for module_id, mcfg in sorted(cfg.modules.items()):
        sigs, cost = run_module(mcfg, ctx)
        module_signals[module_id] = sigs
        module_runs.append((module_id, "ok", cost, "1d", "1d", 0))

    # series 算子要用子 Ctx 重跑模块；每一步的原始输出记到 recorder，供行级哈希取源
    series_recorded = []

    def _runner(mcfg):
        def _step(sub_ctx):
            out = run_module(mcfg, sub_ctx)[0]
            series_recorded.extend(out)
            return out
        return _step

    runners = {m: _runner(mcfg) for m, mcfg in cfg.modules.items()}

    # 3. combos
    combo_rows = []
    combo_summary = []
    combo_gate_allow = []
    for combo in cfg.combos:
        gate_cfg = combo.get("gate")
        # 门禁23#6（low，L6）：与下方 gate_blocked 对齐 is not None——同一判据不两套规则
        combo_phase = phase if gate_cfg is not None else None
        mark = len(series_recorded)
        combo_signals = run_combo(combo, module_signals, phase=combo_phase, runners=runners, ctx=ctx)
        raw_sources = _combo_raw_sources(combo, module_signals, series_recorded[mark:])
        by_key = {}
        for s in raw_sources:
            by_key.setdefault((s.market, s.code, s.date), []).append(s)

        # 门禁21#2(L2)：truthiness 判定让 `gate: {}` 视作无闸（fail-open）——
        # 靠 run_combo 先抛才没出事，重排即炸。统一 is not None（结构合法≠真值）。
        gate_blocked = gate_cfg is not None and phase not in gate_cfg.get("allow", [])
        combo_gate_allow.append(list(gate_cfg["allow"]) if gate_cfg is not None else None)
        for s in combo_signals:
            row_hash = compute_combo_inputs_hash(
                selector_result.rules_hash, selector_result.pool_hash,
                by_key.get((s.market, s.code, s.date), []), s.date, combo_phase)
            combo_rows.append((
                combo["combo_id"], s.market, s.code, s.date, s.direction,
                s.score, s.confidence, canonical_json(s.trace or []), row_hash,
            ))
        combo_summary.append({
            "combo_id": combo["combo_id"],
            "top_n": len(combo_signals),
            "phase": combo_phase,
            "gate_blocked": gate_blocked,
        })

    return DayResult(
        date=date,
        as_of=as_of,
        phase=phase,
        phase_inputs_hash=phase_result.inputs_hash,
        phase_thresholds_json=phase_result.thresholds_json,
        rules_hash=selector_result.rules_hash,
        pool_hash=selector_result.pool_hash,
        module_signals=module_signals,
        module_runs=tuple(module_runs),
        combo_rows=tuple(combo_rows),
        combo_summary=tuple(combo_summary),
        combo_gate_allow=tuple(combo_gate_allow),
        degraded_reasons=tuple(sorted(set(ctx.degraded_reasons))),
        data_as_of=market.data_as_of,
    )
