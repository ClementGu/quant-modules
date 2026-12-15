"""combos 六算子 DSL 验收测试（详设 v3.2.6 §5 / 协议 v2.8 §8）。"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import DataError, Signal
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
