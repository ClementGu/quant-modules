"""combos 六算子 DSL 验收测试（详设 v3.2.6 §5 / 协议 v2.8 §8）。"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import AnalyticsStore, DataError, Signal
from core.context import Ctx
from combos.dsl import (
    apply_output, gate, intersect, parallel, run_combo, series, union, weighted,
)


def _sig(market="sh", code="600000", date="2026-12-10", direction="long", score=0.5,
         confidence=0.5, module_id="trend", trace=None):
    return Signal(market=market, code=code, date=date, direction=direction, score=score,
                  confidence=confidence, reason="t", module_id=module_id, params_hash="p",
                  ttl_days=1, tags=[], trace=trace)


def _ctx(universe):
    return Ctx(date="2026-12-10", as_of=None, freq="1d", clock="", market=None,
               universe=universe, params={}, logger=None, cache=None)


def test_parallel_returns_dict():
    r = parallel({"trend": [_sig()], "dip": []})
    assert set(r) == {"trend", "dip"}
    assert len(r["trend"]) == 1


def test_union_keeps_all_modules():
    a = [_sig(code="600000", module_id="trend"), _sig(code="600001", module_id="trend")]
    b = [_sig(code="600000", module_id="dip")]
    r = union(a, b)
    assert len(r) == 3
    assert [s.module_id for s in r] == ["trend", "trend", "dip"]


def test_intersect_two_streams_min():
    a = [_sig(code="600000", module_id="trend"), _sig(code="600001", module_id="trend")]
    b = [_sig(code="600000", module_id="dip")]
    c = [_sig(code="600002", module_id="sentiment")]
    r = intersect(a, b, c)
    assert [s.code for s in r] == ["600000"]
    assert r[0].module_id == "dip+trend"
    assert r[0].score == max(a[0].score, b[0].score)


def test_intersect_direction_conflict_observe():
    a = [_sig(code="600000", module_id="trend", direction="long")]
    b = [_sig(code="600000", module_id="dip", direction="short")]
    r = intersect(a, b)
    assert len(r) == 1 and r[0].direction == "observe"


def test_weighted_normalization():
    a = [_sig(code="600000", module_id="trend", score=0.8)]
    b = [_sig(code="600000", module_id="dip", score=0.2)]
    r = weighted({"trend": a, "dip": b}, {"trend": 0.5, "dip": 0.5})
    assert len(r) == 1
    assert abs(r[0].score - 0.5) < 1e-9


def test_weighted_empty_weight_error():
    try:
        weighted({"trend": [_sig()]}, {"trend": 0.0})
        assert False, "Σw=0 应 DataError empty_weight"
    except DataError as e:
        assert "empty_weight" in str(e)


def test_gate_allow_and_block():
    s = [_sig()]
    assert gate("normal", ["normal", "ferment"], s) == s
    assert gate("cold", ["normal", "ferment"], s) == []


def test_apply_output_tiebreak():
    s = [_sig(code="600002", score=0.9), _sig(code="600000", score=0.9),
         _sig(code="600001", score=0.9)]
    r = apply_output(s, {"top_n": 3, "min_confidence": 0.0})
    assert [x.code for x in r] == ["600000", "600001", "600002"]


def test_apply_output_min_confidence():
    s = [_sig(score=0.9, confidence=0.5), _sig(score=0.8, confidence=0.9)]
    r = apply_output(s, {"top_n": 10, "min_confidence": 0.8})
    assert len(r) == 1 and r[0].score == 0.8


def test_apply_output_invalid_top_n():
    try:
        apply_output([_sig()], {"top_n": 0, "min_confidence": 0.0})
        assert False, "top_n<=0 应 DataError invalid_top_n"
    except DataError as e:
        assert "invalid_top_n" in str(e)


def test_series_sub_ctx():
    calls = []

    def step_a(ctx):
        calls.append(("a", list(ctx.universe)))
        return [_sig(code="600000"), _sig(code="600001")]

    def step_b(ctx):
        calls.append(("b", list(ctx.universe)))
        return [_sig(code="600000")]

    r = series([step_a, step_b], _ctx([("sh", "600000"), ("sh", "600001"), ("sh", "600002")]))
    assert calls[0] == ("a", [("sh", "600000"), ("sh", "600001"), ("sh", "600002")])
    assert calls[1] == ("b", [("sh", "600000"), ("sh", "600001")])
    assert [s.code for s in r] == ["600000"]


def test_series_empty_stops_downstream():
    calls = []

    def step_a(ctx):
        calls.append("a")
        return []

    def step_b(ctx):
        calls.append("b")
        return []

    r = series([step_a, step_b], _ctx([("sh", "600000")]))
    assert calls == ["a"]
    assert r == []


def test_run_combo_parallel():
    combo = {"combo_id": "t", "gate": None,
             "nodes": [{"op": "parallel", "of": ["trend"]}],
             "output": {"top_n": 20, "min_confidence": 0.0}}
    ms = {"trend": [_sig(code="600000"), _sig(code="600001")]}
    assert len(run_combo(combo, ms)) == 2


def test_run_combo_gate_block_and_allow():
    combo = {"combo_id": "g",
             "gate": {"from": "sentiment.phase", "allow": ["normal", "ferment"]},
             "nodes": [{"op": "parallel", "of": ["dip"]}],
             "output": {"top_n": 10, "min_confidence": 0.0}}
    ms = {"dip": [_sig()]}
    assert run_combo(combo, ms, phase="cold") == []
    assert len(run_combo(combo, ms, phase="normal")) == 1


def test_weighted_per_group_denominator():
    # 每组分母 = 该组参与模块权重和（不是全局总权重）
    a = [_sig(code="600000", module_id="trend", score=0.8)]
    b = [_sig(code="600001", module_id="dip", score=0.2)]
    r = {s.code: s for s in weighted({"trend": a, "dip": b}, {"trend": 0.7, "dip": 0.3})}
    assert abs(r["600000"].score - 0.8) < 1e-9   # 组分母 0.7，仅 trend 参与
    assert abs(r["600001"].score - 0.2) < 1e-9   # 组分母 0.3，仅 dip 参与


def test_weighted_group_zero_weight_error():
    # 组内权重和为 0 → DataError empty_weight
    a = [_sig(code="600000", module_id="trend")]
    try:
        weighted({"trend": a, "dip": []}, {"trend": 0.0, "dip": 1.0})
        assert False, "组内权重和 0 应 DataError empty_weight"
    except DataError as e:
        assert "empty_weight" in str(e)


def test_run_combo_weighted_list_rejected():
    combo = {"combo_id": "w", "gate": None,
             "nodes": [{"op": "weighted", "of": ["trend", "dip"]}],
             "output": {"top_n": 10, "min_confidence": 0.0}}
    try:
        run_combo(combo, {"trend": [], "dip": []})
        assert False, "weighted 的 of 为 list 应 DataError invalid_combo_config"
    except DataError as e:
        assert "invalid_combo_config" in str(e)


def test_run_combo_gate_from_invalid():
    combo = {"combo_id": "g", "gate": {"from": "foo.phase", "allow": ["normal"]},
             "nodes": [{"op": "parallel", "of": ["dip"]}],
             "output": {"top_n": 10, "min_confidence": 0.0}}
    try:
        run_combo(combo, {"dip": []})
        assert False, "gate.from 非 sentiment.phase 应 DataError invalid_combo_config"
    except DataError as e:
        assert "invalid_combo_config" in str(e)


def test_apply_output_top_n_non_int():
    for top_n in ("abc", 2.5):
        try:
            apply_output([_sig()], {"top_n": top_n, "min_confidence": 0.0})
            assert False, f"top_n={top_n!r} 非整数应 DataError invalid_top_n"
        except DataError as e:
            assert "invalid_top_n" in str(e)


def test_run_combo_multi_node_union():
    # C-v3.2.8-8：多 node 输出并集 flatten 汇入 output（节点间默认独立）
    combo = {"combo_id": "multi", "gate": None,
             "nodes": [{"op": "parallel", "of": ["trend"]}, {"op": "union", "of": ["dip"]}],
             "output": {"top_n": 20, "min_confidence": 0.0}}
    ms = {
        "trend": [_sig(code="600000", module_id="trend"), _sig(code="600001", module_id="trend")],
        "dip": [_sig(code="600001", module_id="dip"), _sig(code="600002", module_id="dip")],
    }
    r = run_combo(combo, ms)
    codes = sorted((s.code, s.module_id) for s in r)
    # C-v3.2.9：同 (market,code,date) 归并唯一（600001 在 trend/dip 两路 → 合并为 dip+trend）
    assert codes == [("600000", "trend"), ("600001", "dip+trend"), ("600002", "dip")]


def test_run_combo_merge_ticket_fields():
    combo = {"combo_id": "u", "gate": None,
             "nodes": [{"op": "union", "of": ["trend", "dip"]}],
             "output": {"top_n": 20, "min_confidence": 0.0}}
    ms = {
        "trend": [_sig(code="600000", module_id="trend", direction="long", score=0.8, confidence=0.6)],
        "dip": [_sig(code="600000", module_id="dip", direction="short", score=0.5, confidence=0.9)],
    }
    r = run_combo(combo, ms)
    assert len(r) == 1
    s = r[0]
    assert s.direction == "observe"       # 冲突 → observe
    assert s.score == 0.8                # max
    assert s.confidence == 0.9           # max
    assert s.module_id == "dip+trend"    # 排序 + join
    assert s.reason.startswith("combo_merge:")


def test_union_combo_write_bundle_success():
    # union 同票归并唯一 → write_run_bundle 不撞 sig_combo PK
    import tempfile
    combo = {"combo_id": "u", "gate": None,
             "nodes": [{"op": "union", "of": ["trend", "dip"]}],
             "output": {"top_n": 20, "min_confidence": 0.0}}
    ms = {
        "trend": [_sig(code="600000", module_id="trend")],
        "dip": [_sig(code="600000", module_id="dip")],
    }
    merged = run_combo(combo, ms)
    assert len(merged) == 1
    combo_rows = [("u", s.market, s.code, s.date, s.direction, s.score, s.confidence, "[]") for s in merged]
    with tempfile.TemporaryDirectory() as tmp:
        st = AnalyticsStore(os.path.join(tmp, "analytics.db"))
        try:
            st.write_run_bundle("r1", "v1", "ph", "ch", "uh", "lh", "2026-12-10", "2026-12-10", "cf",
                                "ok", "[]", "s", "f", [], [], combo_rows, "ph", 1, "{}", [("sh", "600000")])
            assert st.conn.execute("SELECT COUNT(*) FROM sig_combo").fetchone()[0] == 1
        finally:
            st.close()


def test_run_combo_gate_allow_invalid():
    combo = {"combo_id": "g", "gate": {"from": "sentiment.phase", "allow": "normal"},
             "nodes": [{"op": "parallel", "of": ["dip"]}],
             "output": {"top_n": 10, "min_confidence": 0.0}}
    try:
        run_combo(combo, {"dip": []})
        assert False, "gate.allow 非数组应 DataError"
    except DataError as e:
        assert "invalid_combo_config" in str(e)


def _combo_with_gate(gate_cfg):
    return {"combo_id": "g", "gate": gate_cfg,
            "nodes": [{"op": "parallel", "of": ["dip"]}],
            "output": {"top_n": 10, "min_confidence": 0.0}}


def test_run_combo_gate_empty_rejected():
    # C6：gate: {} 是 falsy，曾被 `if gate_cfg:` 静默跳过 → 无校验、无门控、fail-open。
    # 现口径：键存在且非 null 时必须含 from + allow；空 dict / 缺键一律 DataError，不许放行。
    for gate_cfg in ({}, {"from": "sentiment.phase"}, {"allow": ["normal"]}):
        combo = _combo_with_gate(gate_cfg)
        try:
            got = run_combo(combo, {"dip": [_sig()]}, phase="cold")
            assert False, f"gate={gate_cfg!r} 应 DataError invalid_combo_config，实际放行 {len(got)} 条"
        except DataError as e:
            assert "invalid_combo_config" in str(e)


def test_run_combo_gate_non_mapping_rejected():
    # gate 为字符串 / 列表 / 整数 / 布尔等非 mapping：同样 DataError，不当成"没有 gate"
    for gate_cfg in ("sentiment.phase", ["normal", "ferment"], 3, False):
        combo = _combo_with_gate(gate_cfg)
        try:
            run_combo(combo, {"dip": [_sig()]}, phase="normal")
            assert False, f"gate={gate_cfg!r} 应 DataError invalid_combo_config"
        except DataError as e:
            assert "invalid_combo_config" in str(e)


def test_run_combo_gate_empty_allow_still_valid_fail_closed():
    # 反向守卫：allow: [] 是合法配置（恒阻断、fail-closed），不能顺手一起拒掉
    combo = _combo_with_gate({"from": "sentiment.phase", "allow": []})
    assert run_combo(combo, {"dip": [_sig()]}, phase="normal") == []


def test_run_combo_gate_missing_key_means_no_gate():
    # 反向守卫：gate 键缺失 ≡ null，不报错、不门控（老 combo 配置兼容）
    combo = {"combo_id": "g", "nodes": [{"op": "parallel", "of": ["dip"]}],
             "output": {"top_n": 10, "min_confidence": 0.0}}
    assert len(run_combo(combo, {"dip": [_sig()]}, phase="cold")) == 1


def test_run_combo_unknown_module():
    combo = {"combo_id": "u", "gate": None,
             "nodes": [{"op": "union", "of": ["trend", "nope"]}],
             "output": {"top_n": 10, "min_confidence": 0.0}}
    try:
        run_combo(combo, {"trend": []})
        assert False, "引用未知模块应 DataError unknown_module"
    except DataError as e:
        assert "unknown_module" in str(e)


# ---------------- 门禁提示：DSL 配置校验负例（门禁 cb9b890） ----------------

def _expect_data_error(fn, needle):
    try:
        fn()
    except DataError as e:
        assert needle in str(e), str(e)
        return
    raise AssertionError(f"应 DataError({needle})")


def test_min_confidence_invalid_types():
    for bad in ("0.5", True, 1.5, -0.1):
        _expect_data_error(lambda b=bad: apply_output([_sig()], {"top_n": 5, "min_confidence": b}),
                          "invalid_min_confidence")
    assert len(apply_output([_sig(confidence=0.6)], {"min_confidence": None})) == 1  # null → 默认 0.0


def test_intersect_requires_two_distinct_modules():
    for of in (["trend"], ["trend", "trend"]):
        combo = {"combo_id": "t", "nodes": [{"op": "intersect", "of": of}], "output": {"top_n": 5}}
        _expect_data_error(lambda c=combo: run_combo(c, {"trend": [_sig()]}), "intersect")


def test_weighted_weight_invalid_types():
    for bad in ("1.0", True, float("nan"), float("inf"), -1):
        _expect_data_error(lambda b=bad: weighted({"trend": [_sig()]}, {"trend": b}), "invalid_weight")


def test_run_combo_malformed_nodes():
    base = {"combo_id": "t", "output": {"top_n": 5}}
    ms = {"trend": [_sig()]}
    bad_nodes = [
        "trend",                                          # nodes 非 list
        {"op": "parallel", "of": ["trend"]},              # nodes 为 mapping
        ["not-a-dict"],                                   # node 非 mapping
        [{"of": ["trend"]}],                              # node 缺 op
        [{"op": "parallel"}],                             # 缺 of
        [{"op": "parallel", "of": "trend"}],             # of 非 list
        [{"op": "series", "steps": "trend"}],            # steps 非 list
    ]
    for nodes in bad_nodes:
        _expect_data_error(lambda n=nodes: run_combo(dict(base, nodes=n), ms), "invalid_combo_config")


def test_run_combo_series_reachable_via_runners():
    """series 节点由 runners + ctx 驱动（run.py 传入），串联后只保留交集票。"""
    seen = []

    def step_a(ctx):
        seen.append(list(ctx.universe))
        return [_sig(code="600000"), _sig(code="600001", module_id="dip")]

    def step_b(ctx):
        seen.append(list(ctx.universe))
        return [_sig(code="600001", module_id="dip")]

    combo = {"combo_id": "s", "nodes": [{"op": "series", "steps": ["a", "b"]}], "output": {"top_n": 5}}
    ctx = _ctx([("sh", "600000"), ("sh", "600001"), ("sh", "600002")])
    out = run_combo(combo, {}, runners={"a": step_a, "b": step_b}, ctx=ctx)
    assert [s.code for s in out] == ["600001"]
    assert seen == [[("sh", "600000"), ("sh", "600001"), ("sh", "600002")], [("sh", "600000"), ("sh", "600001")]]


# ---------------- 门禁 24812d8：weighted 经 run_combo 可达 + 配置校验补充 ----------------

def test_run_combo_weighted_reachable():
    """门禁 high 回归：weighted 的 of 是权重 mapping（非字符串数组），必须经 run_combo 可达，不被前置校验误拦。"""
    combo = {"combo_id": "w", "nodes": [{"op": "weighted", "of": {"trend": 0.6, "dip": 0.4}}],
             "output": {"top_n": 5}}
    ms = {"trend": [_sig(code="600000", score=0.8, module_id="trend")],
          "dip": [_sig(code="600000", score=0.4, module_id="dip")]}
    out = run_combo(combo, ms)
    assert len(out) == 1 and out[0].code == "600000"
    direct = weighted({"trend": ms["trend"], "dip": ms["dip"]}, {"trend": 0.6, "dip": 0.4})
    assert abs(out[0].score - direct[0].score) < 1e-12  # 与直接调 weighted() 的合成分一致


def test_run_combo_weighted_of_invalid():
    for bad in (["trend"], "trend", {}, 3):
        combo = {"combo_id": "w", "nodes": [{"op": "weighted", "of": bad}], "output": {"top_n": 5}}
        _expect_data_error(lambda b=bad: run_combo({"combo_id": "w", "nodes": [{"op": "weighted", "of": b}],
                                                   "output": {"top_n": 5}}, {"trend": [_sig()]}),
                          "invalid_combo_config")


def test_run_combo_nodes_wrong_type_not_coerced():
    """nodes: "" / 0 / false 不得被 `or []` 静默规约为空列表。"""
    for bad in ("", 0, False):
        _expect_data_error(lambda b=bad: run_combo({"combo_id": "t", "nodes": b, "output": {}}, {}),
                          "invalid_combo_config")
    assert run_combo({"combo_id": "t", "output": {}}, {}) == []       # nodes 缺失 → 空
    assert run_combo({"combo_id": "t", "nodes": None, "output": {}}, {}) == []  # null → 空


def test_output_non_mapping_rejected():
    for bad in ([10], "x", 3, True):
        _expect_data_error(lambda b=bad: apply_output([_sig()], b), "invalid_output")
    assert len(apply_output([_sig()], None)) == 1  # output: null → 默认配置


def test_module_existence_checked_per_operator_mapping():
    """series 读 runners、其余读 module_signals：只在另一侧映射里不算存在。"""
    series_only = {"combo_id": "s", "nodes": [{"op": "series", "steps": ["a"]}], "output": {}}
    _expect_data_error(lambda: run_combo(series_only, {"a": [_sig()]}, runners={}, ctx=_ctx([])),
                      "unknown_module")
    parallel_only = {"combo_id": "p", "nodes": [{"op": "parallel", "of": ["a"]}], "output": {}}
    _expect_data_error(lambda: run_combo(parallel_only, {}, runners={"a": lambda c: [_sig()]},
                                          ctx=_ctx([])), "unknown_module")


def main():
    import traceback
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except Exception:
            failed += 1
            print(f"FAIL {fn.__name__}")
            traceback.print_exc()
    total = len(tests)
    print(f"{total - failed}/{total} PASS")
    if failed:
        sys.exit(1)
    print("ALL PASS")


if __name__ == "__main__":
    main()
