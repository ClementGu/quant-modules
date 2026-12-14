"""模块骨架：ModuleBase / ModuleConfig / module.yaml 加载（详设 v3.1 §3.4）。"""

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
    """从 params_schema 的 default 值解析出实际 params（供 params_hash 用）。"""
    params = {}
    for key, spec in (params_schema or {}).items():
        if isinstance(spec, dict) and "default" in spec:
            params[key] = spec["default"]
    return params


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
            id=data["id"],
            name=data["name"],
            category=data["category"],
            version=data["version"],
            entry=data["entry"],
            inputs=_require_str_list(data["inputs"], "inputs", path),
            outputs=_require_str_list(data["outputs"], "outputs", path),
            warmup_days=_require_int(data["warmup_days"], "warmup_days", path),
            cost_ms_budget=_require_int(data["cost_ms_budget"], "cost_ms_budget", path),
            params_schema=_require_dict(data["params_schema"], "params_schema", path),
            score_calibration=data["score_calibration"],
            degradable=_require_bool(data["degradable"], "degradable", path),
            min_freq=data["min_freq"],
            on_below_min=data["on_below_min"],
        )
    except EnvError:
        raise
    except Exception as e:
        raise EnvError(f"module.yaml 字段类型非法: {path}: {e}") from e
    cfg.params = _resolve_params(cfg.params_schema)
    return cfg
