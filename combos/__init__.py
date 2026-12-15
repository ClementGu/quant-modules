"""combos 六算子 DSL（详设 v3.2.6 §5）。"""

from .dsl import (
    apply_output,
    gate,
    intersect,
    parallel,
    run_combo,
    series,
    union,
    weighted,
)

__all__ = [
    "apply_output", "gate", "intersect", "parallel", "run_combo",
    "series", "union", "weighted",
]
