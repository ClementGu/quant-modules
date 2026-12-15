"""selector 声明式配置 schema + 校验（详设 v3.2.2 §4.1 / §4.4）。"""

from dataclasses import dataclass, field

from core.errors import DataError, EnvError

# board 合法值全集（仅作校验；筛选选择只来自 cfg.boards，engine 零硬编码）
_KNOWN_BOARDS = {"main", "gem", "star", "bse"}


@dataclass
class SelectorConfig:
    name: str
    version: int
    boards: list[str]           # main|gem|star|bse 子集
    exclude_st: bool
    listed_days_min: int        # >=0；0=不启用
    exclude_suspended: bool
    kinds: list[str] = field(default_factory=lambda: ["stock"])   # kind 走配置
    min_amount_cents: int | None = None


def _to_dict(cfg: SelectorConfig) -> dict:
    return {
        "name": cfg.name,
        "version": cfg.version,
        "boards": list(cfg.boards),
        "exclude_st": cfg.exclude_st,
        "listed_days_min": cfg.listed_days_min,
        "exclude_suspended": cfg.exclude_suspended,
        "kinds": list(cfg.kinds),
        "min_amount_cents": cfg.min_amount_cents,
    }


def canonical_yaml(cfg: SelectorConfig) -> str:
    """排序键、去注释、统一缩进的规范化配置文本（服务 rules_hash，可人眼 diff）。"""
    import yaml
    return yaml.safe_dump(
        _to_dict(cfg),
        sort_keys=True,
        default_flow_style=False,
        allow_unicode=False,
        width=1000000,
    )


def _require_str(value, field, path):
    if not isinstance(value, str):
        raise EnvError(f"selector 配置 {field} 必须为字符串: {path}")
    return value


def _require_int(value, field, path):
    if isinstance(value, bool) or not isinstance(value, int):
        raise EnvError(f"selector 配置 {field} 必须为整数: {path}")
    return value


def _require_bool(value, field, path):
    if not isinstance(value, bool):
        raise EnvError(f"selector 配置 {field} 必须为 bool（true/false）: {path}")
    return value


def _require_str_list(value, field, path):
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise EnvError(f"selector 配置 {field} 必须为字符串数组: {path}")
    return list(value)


def load_config(path) -> SelectorConfig:
    """加载 selector 配置；缺文件/缺字段/类型错 → EnvError(2)；board 未知值 → DataError(1)。"""
    import yaml
    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except FileNotFoundError as e:
        raise EnvError(f"selector 配置缺失: {path}") from e
    except Exception as e:
        raise EnvError(f"selector 配置解析失败: {path}: {e}") from e

    if not isinstance(data, dict):
        raise EnvError(f"selector 配置顶层必须为 dict: {path}")

    required = ("name", "version", "boards", "exclude_st", "listed_days_min", "exclude_suspended")
    missing = [k for k in required if k not in data]
    if missing:
        raise EnvError(f"selector 配置缺字段: {', '.join(missing)}")

    boards = _require_str_list(data["boards"], "boards", path)

    # board 未知值 → DataError(1)（§4.5）
    unknown = [b for b in boards if b not in _KNOWN_BOARDS]
    if unknown:
        raise DataError(f"board 出现未知值: {unknown}（合法 {sorted(_KNOWN_BOARDS)}）")

    cfg = SelectorConfig(
        name=_require_str(data["name"], "name", path),
        version=_require_int(data["version"], "version", path),
        boards=boards,
        exclude_st=_require_bool(data["exclude_st"], "exclude_st", path),
        listed_days_min=_require_int(data["listed_days_min"], "listed_days_min", path),
        exclude_suspended=_require_bool(data["exclude_suspended"], "exclude_suspended", path),
        kinds=_require_str_list(data.get("kinds", ["stock"]), "kinds", path),
        min_amount_cents=data.get("min_amount_cents"),
    )

    if cfg.listed_days_min < 0:
        raise DataError(f"listed_days_min 必须 >= 0，got {cfg.listed_days_min}")

    if cfg.min_amount_cents is not None and (
        isinstance(cfg.min_amount_cents, bool)
        or not isinstance(cfg.min_amount_cents, int)
        or cfg.min_amount_cents < 0
    ):
        raise EnvError(f"selector 配置 min_amount_cents 必须为非负整数或 null: {path}")

    return cfg
