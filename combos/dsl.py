"""combos 六算子 DSL（详设 v3.2.6 §5 / 协议 v2.8 §8）。"""

from collections import defaultdict
from dataclasses import replace
import math

from core.context import Ctx
from core.errors import DataError
from core.signal import Signal


def _is_number(x) -> bool:
    return not isinstance(x, bool) and isinstance(x, (int, float)) and math.isfinite(x)


def _resolve_direction(directions) -> str:
    """冲突裁决：方向冲突（long vs short）→ observe；同向 → 主流；无方向 → observe。"""
    non_obs = [d for d in directions if d != "observe"]
    if "long" in non_obs and "short" in non_obs:
        return "observe"
    if non_obs:
        return non_obs[0]
    return "observe"


def _raw_score(s: Signal) -> float:
    """从模块信号的 trace 取 raw_score；缺省回退到 norm_score（=score）。"""
    if s.trace:
        t = s.trace[0]
        if isinstance(t, dict) and "raw_score" in t:
            return float(t["raw_score"])
    return float(s.score)


def parallel(modules) -> dict[str, list[Signal]]:
    """并联：独立并行，各自产出，互不影响。返回 dict[module_id, list[Signal]]。"""
    return {k: list(v) for k, v in modules.items()}


def union(*streams) -> list[Signal]:
    """并集：多路 list[Signal] 合并；同 (market,code,date) 多 module 各自独立保留（不合并）。"""
    return [s for stream in streams for s in stream]


def intersect(*streams) -> list[Signal]:
    """交集：同 (market,code,date) 至少两路都出信号才保留（§5.3 同票字段）。"""
    groups = defaultdict(list)
    for i, stream in enumerate(streams):
        for s in stream:
            groups[(s.market, s.code, s.date)].append((i, s))

    out = []
    for key, items in groups.items():
        src = {i for i, _ in items}
        if len(src) < 2:
            continue
        sigs = [s for _, s in items]
        module_ids = "+".join(sorted({s.module_id for s in sigs}))
        merged_trace = []
        for s in sigs:
            if s.trace:
                merged_trace.extend(s.trace)
        out.append(Signal(
            market=key[0], code=key[1], date=key[2],
            direction=_resolve_direction([s.direction for s in sigs]),
            score=max(s.score for s in sigs),
            confidence=max(s.confidence for s in sigs),
            reason=f"intersect:{module_ids}",
            module_id=module_ids,
            params_hash="combo",
            ttl_days=1,
            tags=[],
            trace=merged_trace,
        ))
    return out


def weighted(streams, weights) -> list[Signal]:
    """加权：Σ(w_i×norm_i)/Σw_i 合成单信号；Σw_i==0 → DataError empty_weight。

    权重须为有限非负实数（bool/字符串/NaN/负数 → DataError invalid_weight），不静默 float()。
    """
    for m, w in weights.items():
        if not _is_number(w) or w < 0:
            raise DataError(f"invalid_weight: weighted.of[{m!r}]={w!r} 须为有限非负数")
    total_w = sum(float(weights.get(k, 0.0)) for k in streams)
    if total_w == 0:
        raise DataError("empty_weight: Σw_i == 0")
    groups = defaultdict(list)
    for module_id, stream in streams.items():
        w = float(weights.get(module_id, 0.0))
        for s in stream:
            groups[(s.market, s.code, s.date)].append((module_id, s, w))

    out = []
    for key, items in groups.items():
        group_w = sum(w for _, _, w in items)
        if group_w == 0:
            raise DataError("empty_weight: 组内权重和为 0")
        score = sum(w * s.score for _, s, w in items) / group_w
        confidence = sum(w * s.confidence for _, s, w in items) / group_w
        module_ids = "+".join(sorted({m for m, _, _ in items}))
        trace = [
            {
                "module_id": m,
                "raw_score": _raw_score(s),
                "norm_score": s.score,
                "weight": w,
                "contribution": w * s.score / group_w,
            }
            for m, s, w in items
        ]
        out.append(Signal(
            market=key[0], code=key[1], date=key[2],
            direction=_resolve_direction([s.direction for _, s, _ in items]),
            score=score,
            confidence=confidence,
            reason=f"weighted:{module_ids}",
            module_id=module_ids,
            params_hash="combo",
            ttl_days=1,
            tags=[],
            trace=trace,
        ))
    return out


def gate(phase, allow, stream) -> list[Signal]:
    """门控：phase ∈ allow → 原样放行；否则阻断 → 空（run 记 gate_blocked）。"""
    if phase in allow:
        return list(stream)
    return []


def series(steps, inputs: Ctx) -> list[Signal]:
    """串联：A 输出 (market,code) 集合作为 B 的输入候选（子 Ctx）。前级无输出→后级不跑。"""
    ctx = inputs
    for i, step in enumerate(steps):
        out = step(ctx)
        if i == len(steps) - 1:
            return list(out)
        codes = sorted({(s.market, s.code) for s in out})
        if not codes:
            return []
        ctx = replace(ctx, universe=codes)
    return []


def apply_output(stream, output_cfg) -> list[Signal]:
    """§5.4：confidence≥min_confidence 过滤 → score↓ → 同分 (market,code)↑ → 取前 top_n。

    output_cfg 缺失/None → 视同空配置；非 mapping（如 `output: [10]`）→ DataError invalid_output，
    不让 .get 的 AttributeError 漏成 exit 2「环境不足」。
    """
    if output_cfg is None:
        output_cfg = {}
    if not isinstance(output_cfg, dict):
        raise DataError(f"invalid_output: output 必须为 mapping，got {output_cfg!r}")
    top_n = output_cfg.get("top_n")
    min_confidence = output_cfg.get("min_confidence", 0.0)
    if min_confidence is None:  # 键存在但为 null → 视同默认 0.0
        min_confidence = 0.0
    if not _is_number(min_confidence) or not (0.0 <= min_confidence <= 1.0):
        raise DataError(
            f"invalid_min_confidence: min_confidence={min_confidence!r} 须为 [0,1] 内的数值")
    if top_n is not None:
        if isinstance(top_n, bool) or not isinstance(top_n, int):
            raise DataError(f"invalid_top_n: top_n={top_n!r} 必须为整数")
        if top_n <= 0:
            raise DataError(f"invalid_top_n: top_n={top_n} 必须 > 0")
    kept = [s for s in stream if s.confidence >= min_confidence]
    kept.sort(key=lambda s: (-s.score, s.market, s.code))
    if top_n is not None:
        kept = kept[: top_n]
    return kept


def _merge_tickets(stream) -> list[Signal]:
    """C-v3.2.9：按 (market,code,date) 归并唯一（同 intersect 合票规则）。

    direction 冲突→observe、score/confidence=max、module_id=+join(sorted unique)、
    trace 合并、ttl_days=max。避免 union/multi-node 同票多信号撞 sig_combo PK。
    """
    groups = defaultdict(list)
    for s in stream:
        groups[(s.market, s.code, s.date)].append(s)
    out = []
    for key, items in groups.items():
        if len(items) == 1:
            out.append(items[0])
            continue
        module_ids = "+".join(sorted({s.module_id for s in items}))
        merged_trace = []
        for s in items:
            if s.trace:
                merged_trace.extend(s.trace)
        out.append(Signal(
            market=key[0], code=key[1], date=key[2],
            direction=_resolve_direction([s.direction for s in items]),
            score=max(s.score for s in items),
            confidence=max(s.confidence for s in items),
            reason=f"combo_merge:{module_ids}",
            module_id=module_ids,
            params_hash="combo",
            ttl_days=max(s.ttl_days for s in items),
            tags=[],
            trace=merged_trace,
        ))
    return out


def _module_list(node, key) -> list[str]:
    """节点 `of` / `steps` 必须是非空字符串数组（非 list / 含非 str → DataError invalid_combo_config）。"""
    v = node.get(key)
    if not isinstance(v, list) or not v or not all(isinstance(x, str) for x in v):
        raise DataError(f"invalid_combo_config: {key} 必须为非空字符串数组，got {v!r}")
    return list(v)


def run_combo(combo, module_signals, phase=None, runners=None, ctx=None) -> list[Signal]:
    """执行一条 combo：nodes 有序执行 → flatten → gate（若有）→ output。

    - module_signals: dict[module_id, list[Signal]]（已算好的模块信号）。
    - phase: gate 的 phase 字符串（由调度器经 sig_phase 表读取；无 gate 则 None）。
    - runners/ctx: series 需要（dict[module_id, callable(ctx)->list[Signal]] + 初始 ctx）。
    """
    # C6 修复：gate 的合法形态只有 null 或完整 {from, allow}（设计 §5.1）。
    # 不能用 `if gate_cfg:` 判"有没有 gate"——{} 是 falsy，会被静默跳过 → 无校验、无门控、fail-open。
    # 键存在且非 null 时：空 dict / 字符串 / 列表 / 非 mapping 一律 DataError invalid_combo_config（畸形配置不静默吞）。
    gate_cfg = combo.get("gate")
    gate_allow = None
    if gate_cfg is not None:
        if not isinstance(gate_cfg, dict) or not gate_cfg:
            raise DataError(
                f"invalid_combo_config: gate 必须为 null 或非空 {{from, allow}} mapping，got {gate_cfg!r}"
            )
        if "from" not in gate_cfg or "allow" not in gate_cfg:
            raise DataError(f"invalid_combo_config: gate 必须同时含 from 与 allow，got {gate_cfg!r}")
        if gate_cfg["from"] != "sentiment.phase":
            raise DataError(f"invalid_combo_config: gate.from 必须为 sentiment.phase，got {gate_cfg!r}")
        gate_allow = gate_cfg["allow"]
        if not isinstance(gate_allow, list) or not all(isinstance(x, str) for x in gate_allow):
            raise DataError(f"invalid_combo_config: gate.allow 必须为字符串数组，got {gate_allow!r}")

    # C-v3.2.8-8：nodes 有序但节点间默认独立（仅 series 显式串联），多 node 输出并集 flatten 汇入 output
    # 门禁提示：`or []` 会把 nodes: "" / 0 / false 静默规约成空列表——只在键缺失/为 null 时给默认值
    nodes = combo.get("nodes")
    if nodes is None:
        nodes = []
    if not isinstance(nodes, list):
        raise DataError(f"invalid_combo_config: nodes 必须为列表，got {nodes!r}")
    node_streams = []
    for node in nodes:
        if not isinstance(node, dict) or not isinstance(node.get("op"), str):
            raise DataError(f"invalid_combo_config: node 必须为含字符串 op 的 mapping，got {node!r}")
        op = node["op"]
        # 按 op 分流校验（门禁 high：weighted 的 of 是权重 mapping，不是字符串数组，不能走 _module_list）；
        # 模块存在性按算子实际读取的映射校验：series 读 runners，其余读 module_signals（不查并集）
        of = steps = wof = None
        if op == "series":
            steps = _module_list(node, "steps")
            for m in steps:
                if m not in (runners or {}):
                    raise DataError(f"unknown_module: {m}")
        elif op == "weighted":
            wof = node.get("of")
            if (not isinstance(wof, dict) or not wof
                    or not all(isinstance(k, str) for k in wof)):
                raise DataError(f"invalid_combo_config: weighted 的 of 必须为非空 {{module_id: weight}} mapping，got {wof!r}")
            for m in wof:
                if m not in module_signals:
                    raise DataError(f"unknown_module: {m}")
        elif op in ("parallel", "union", "intersect"):
            of = _module_list(node, "of")
            for m in of:
                if m not in module_signals:
                    raise DataError(f"unknown_module: {m}")
        else:
            raise DataError(f"未知算子 {op!r}")
        if op == "parallel":
            d = parallel({m: module_signals[m] for m in of})
            node_streams.append([s for v in d.values() for s in v])
        elif op == "union":
            node_streams.append(union(*[module_signals[m] for m in of]))
        elif op == "intersect":
            # 至少两路**不同**模块：of: [trend] 恒空、of: [trend, trend] 实为单路——均属配置错误，fail-closed
            if len(set(of)) < 2:
                raise DataError(f"invalid_combo_config: intersect.of 至少两路不同模块，got {of!r}")
            node_streams.append(intersect(*[module_signals[m] for m in of]))
        elif op == "weighted":
            node_streams.append(weighted({m: module_signals[m] for m in wof}, wof))
        elif op == "series":
            if runners is None or ctx is None:
                raise DataError("series 算子需要 runners 与 ctx")
            node_streams.append(series([runners[m] for m in steps], ctx))

    stream = [s for st in node_streams for s in st]

    if gate_allow is not None:
        stream = gate(phase, gate_allow, stream)

    # C-v3.2.9：output 前按 (market,code,date) 归并唯一，避免 sig_combo PK 冲突
    stream = _merge_tickets(stream)

    # output 缺失/null → 默认；非 mapping（如 output: [10]）由 apply_output 报 DataError，不静默吞成 {}
    return apply_output(stream, combo.get("output"))
