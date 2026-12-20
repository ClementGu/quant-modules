"""回测配置 backtest.yaml 的加载与校验（第4单设计 v2.2 §3.2）。"""

import hashlib
import math as _math   # 门禁26#11：import 压在 docstring 之上会让 __doc__ 变 None
import os
from dataclasses import dataclass
from typing import Mapping

import yaml

from core.errors import DataError, EnvError
from core.signal import canonical_json


@dataclass(frozen=True)
class SizingConfig:
    mode: str
    position_pct: float
    max_positions: int
    lot_size: int


@dataclass(frozen=True)
class ExecutionConfig:
    fill_price: str
    max_order_amount_cents: int
    participation_max: float
    one_price_bar_unfillable: bool


@dataclass(frozen=True)
class ExitConfig:
    hold_days_max: int
    stop_loss_pct: float | None
    take_profit_pct: float | None


@dataclass(frozen=True)
class BacktestConfig:
    name: str
    combo_id: str
    selector_config: str            # 相对仓库根的路径
    capital_initial_cents: int
    sizing: SizingConfig
    execution: ExecutionConfig
    exit: ExitConfig
    cost_profile: str               # 费率配置目录（相对仓库根），内含 cost_profile*.yaml
    dq_min_bars_per_day: int
    params_hash: str                # bt_params_hash


_TOP_REQUIRED = ("name", "version", "combo_id", "selector_config", "capital_initial_cents",
                 "sizing", "execution", "exit", "cost_profile", "dq")
_NUM = (int, float)


def _missing(section, key):
    return EnvError(f"bt_config_missing:{section}.{key}" if section else f"bt_config_missing:{key}")


def _invalid(section, key, got):
    return EnvError(f"bt_config_invalid:{section}.{key} got {got!r}" if section
                    else f"bt_config_invalid:{key} got {got!r}")


def _require(data, key, types, section=""):
    if not isinstance(data, Mapping) or key not in data or data[key] is None:
        raise _missing(section, key)
    v = data[key]
    if isinstance(v, bool) or not isinstance(v, types):
        raise _invalid(section, key, v)
    return v


def _positive_int(data, key, section=""):
    v = _require(data, key, int, section)
    if v <= 0:
        raise _invalid(section, key, v)
    return v


def _rel_path(repo_root, value, key):
    if os.path.isabs(value):
        raise _invalid("", key, value)
    return os.path.normpath(os.path.join(repo_root, value))


def load_backtest_config(path, repo_root) -> BacktestConfig:
    """缺字段 → EnvError(2) bt_config_missing:<字段>；类型错 → bt_config_invalid:<字段>；
    stop_loss_pct / take_profit_pct ≤ 0 → DataError(1) invalid_param。"""
    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except OSError as e:
        raise EnvError(f"bt_config_missing:{path}: {e}") from e
    except yaml.YAMLError as e:
        raise EnvError(f"bt_config_invalid:{path} 解析失败: {e}") from e
    if not isinstance(data, Mapping):
        raise EnvError(f"bt_config_invalid:{path} 顶层须为 mapping")
    # 门禁 P15：_TOP_REQUIRED 从死常量接线为权威缺字段清单（逐项类型校验仍在其后）
    for k in _TOP_REQUIRED:
        if k not in data:
            raise _missing("", k)

    name = _require(data, "name", str)
    # 门禁 N15：version 值不再被丢弃——未知版本按当前 schema 解读是静默猜测
    ver = _require(data, "version", int)
    if isinstance(ver, bool) or ver != 1:
        raise _invalid("", "version", ver)
    combo_id = _require(data, "combo_id", str)
    selector_config = _rel_path(repo_root, _require(data, "selector_config", str), "selector_config")
    capital = _positive_int(data, "capital_initial_cents")
    cost_dir = _rel_path(repo_root, _require(data, "cost_profile", str), "cost_profile")

    sizing = _require(data, "sizing", Mapping)
    if _require(sizing, "mode", str, "sizing") != "fixed_pct":
        raise _invalid("sizing", "mode", sizing.get("mode"))
    position_pct = _require(sizing, "position_pct", _NUM, "sizing")
    if not 0 < position_pct <= 1:
        raise _invalid("sizing", "position_pct", position_pct)
    lot_size = _positive_int(sizing, "lot_size", "sizing")
    s_cfg = SizingConfig("fixed_pct", float(position_pct), _positive_int(sizing, "max_positions", "sizing"), lot_size)

    execution = _require(data, "execution", Mapping)
    if _require(execution, "fill_price", str, "execution") != "next_open":
        raise _invalid("execution", "fill_price", execution.get("fill_price"))
    participation = _require(execution, "participation_max", _NUM, "execution")
    if not 0 < participation <= 1:
        raise _invalid("execution", "participation_max", participation)
    one_price = execution.get("one_price_bar_unfillable")
    if not isinstance(one_price, bool):
        raise _missing("execution", "one_price_bar_unfillable") if one_price is None else \
            _invalid("execution", "one_price_bar_unfillable", one_price)
    if one_price is not True:
        # Q2 定稿：可成交性只看开盘价（开盘即涨停买不到）。首版不支持关闭这条悲观规则。
        raise DataError(f"invalid_param: execution.one_price_bar_unfillable 只支持 true，got {one_price!r}")
    e_cfg = ExecutionConfig("next_open", _positive_int(execution, "max_order_amount_cents", "execution"),
                            float(participation), True)

    exit_cfg = _require(data, "exit", Mapping)
    hold = _positive_int(exit_cfg, "hold_days_max", "exit")
    for key in ("stop_loss_pct", "take_profit_pct"):
        if key not in exit_cfg:   # 门禁 N31：缺键 ≠ 显式 null（拼错键名不得静默关闸）
            raise _missing("exit", key)
        v = exit_cfg[key]
        if v is None:
            continue
        # 门禁21#15(M15)：类型错=配置不可读 → EnvError bt_config_invalid(2)；
        # 仅值域 ≤0 才是数据类 invalid_param(1)。此前混分型违背本函数 docstring。
        if isinstance(v, bool) or not isinstance(v, _NUM):
            raise _invalid("exit", key, v)
        if not _math.isfinite(float(v)) or v <= 0:
            # 门禁23#7（low，L7）：YAML .nan/.inf 过 _NUM 且 `<=0` 恒 False——NaN 会让
            # _exit_reason 两侧比较恒假、静默关掉止损/止盈。加载期即拒。
            raise DataError(f"invalid_param: exit.{key} 须为有限正数或 null，got {v!r}")
    x_cfg = ExitConfig(hold, exit_cfg.get("stop_loss_pct"), exit_cfg.get("take_profit_pct"))

    dq = _require(data, "dq", Mapping)
    dq_min = _positive_int(dq, "min_bars_per_day", "dq")

    normalized = {k: v for k, v in data.items() if k != "name"}
    params_hash = hashlib.sha256(canonical_json(normalized).encode("utf-8")).hexdigest()

    return BacktestConfig(
        name=name, combo_id=combo_id, selector_config=selector_config,
        capital_initial_cents=capital, sizing=s_cfg, execution=e_cfg, exit=x_cfg,
        cost_profile=cost_dir, dq_min_bars_per_day=dq_min, params_hash=params_hash,
    )
