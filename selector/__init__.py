"""selector 声明式筛选层（详设 v3.2.2 §4）。"""

from .config import SelectorConfig, canonical_yaml, load_config
from .engine import UniverseResult, apply_selector, compute_pool_hash, compute_rules_hash

__all__ = [
    "SelectorConfig", "canonical_yaml", "load_config",
    "UniverseResult", "apply_selector", "compute_pool_hash", "compute_rules_hash",
]
