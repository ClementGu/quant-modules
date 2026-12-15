"""模块骨架：ModuleBase / ModuleConfig / module.yaml 加载（详设 v3.2.2 §3.4）。"""

import copy
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from .context import Ctx
from .errors import EnvError
from .signal import Signal

# module.yaml 必填字段（缺任一 → EnvError(2)）
_REQUIRED_FIELDS = [
    "id", "name", "category", "version", "entry", "inputs", "outputs",
    "warmup_days", "cost_ms_budget", "params_schema", "score_calibration",
    "degradable", "min_freq", "on_below_min",
]


def _resolve_params(params_schema) -> dict:
    """从 params_schema 的 default 值解析出实际 params（供 params_hash 用）。

    PR#1 低危：deepcopy 默认值，避免可变 default（list/dict）跨实例别名泄漏。

    C-v3.2.9-3：thresholds 内联 dict 里的 smooth/pct_window 是 params_schema 顶层的投影，
    单一真相源 = params_schema，加载时用顶层值覆盖 thresholds 同名键（thresholds_json
    落库的是覆盖后的最终值）。两处显式写死但不等由 selfcheck 静态拦截（thresholds_param_conflict）。
    """
    params = {}
    for key, spec in (params_schema or {}).items():
        if isinstance(spec, dict) and "default" in spec:
            params[key] = copy.deepcopy(spec["default"])
    thresholds = params.get("thresholds")
    if isinstance(thresholds, dict):
        for key in params:
            if key != "thresholds" and key in thresholds:
                thresholds[key] = copy.deepcopy(params[key])
    return params


def _require_str(value, field, path) -> str:
    if not isinstance(value, str):
        raise EnvError(f"module.yaml {field} 必须为字符串: {path}")
    return value


def _require_str_list(value, field, path) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise EnvError(f"module.yaml {field} 必须为字符串数组: {path}")
    return list(value)


def _require_int(value, field, path) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise EnvError(f"module.yaml {field} 必须为整数: {path}")
    return value


def _require_bool(value, field, path) -> bool:
    if not isinstance(value, bool):
        raise EnvError(f"module.yaml {field} 必须为 bool（true/false）: {path}")
    return value


def _require_dict(value, field, path) -> dict:
    if not isinstance(value, dict):
        raise EnvError(f"module.yaml {field} 必须为 dict: {path}")
    return dict(value)


@dataclass
class ModuleConfig:
    id: str
    name: str
    category: str
    version: str
    entry: str
    inputs: list[str]
    outputs: list[str]
    warmup_days: int
    cost_ms_budget: int
    params_schema: dict
    score_calibration: str
    degradable: bool
    min_freq: str
    on_below_min: str
    params: dict = field(default_factory=dict)


class ModuleBase(ABC):
    def __init__(self, config: ModuleConfig):
        self.config = config

    @abstractmethod
    def run(self, ctx: Ctx) -> list[Signal]:
        ...


def load_module_yaml(path) -> ModuleConfig:
    """加载 module.yaml；缺字段 / 字段类型非法 → EnvError(2)。"""
    try:
        import yaml
    except ImportError as e:
        raise EnvError("PyYAML 缺失，无法加载 module.yaml") from e
    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except FileNotFoundError as e:
        raise EnvError(f"module.yaml 缺失: {path}") from e
    except Exception as e:
        raise EnvError(f"module.yaml 解析失败: {e}") from e

    if not isinstance(data, dict):
        raise EnvError(f"module.yaml 顶层必须为 dict: {path}")

    missing = [k for k in _REQUIRED_FIELDS if k not in data]
    if missing:
        raise EnvError(f"module.yaml 缺字段: {', '.join(missing)}")

    try:
        cfg = ModuleConfig(
            id=_require_str(data["id"], "id", path),
            name=_require_str(data["name"], "name", path),
            category=_require_str(data["category"], "category", path),
            version=_require_str(data["version"], "version", path),
            entry=_require_str(data["entry"], "entry", path),
            inputs=_require_str_list(data["inputs"], "inputs", path),
            outputs=_require_str_list(data["outputs"], "outputs", path),
            warmup_days=_require_int(data["warmup_days"], "warmup_days", path),
            cost_ms_budget=_require_int(data["cost_ms_budget"], "cost_ms_budget", path),
            params_schema=_require_dict(data["params_schema"], "params_schema", path),
            score_calibration=_require_str(data["score_calibration"], "score_calibration", path),
            degradable=_require_bool(data["degradable"], "degradable", path),
            min_freq=_require_str(data["min_freq"], "min_freq", path),
            on_below_min=_require_str(data["on_below_min"], "on_below_min", path),
        )
    except EnvError:
        raise
    except Exception as e:
        raise EnvError(f"module.yaml 字段类型非法: {path}: {e}") from e
    cfg.params = _resolve_params(cfg.params_schema)
    return cfg
