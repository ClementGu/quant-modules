"""quant-modules core 基础层（详设 v3.1 §3）。"""

from .analytics import AnalyticsStore, canonical_json, compute_run_params_hash
from .context import (
    ATTR_SCHEMA_VERSION,
    Bar,
    Ctx,
    MarketReader,
    Meta,
    SqliteMarketReader,
    SymbolAttr,
)
from .errors import DataError, EnvError, ExitCode, QuantError
from .module import ModuleBase, ModuleConfig, load_module_yaml
from .signal import VALID_PREFIX, Signal, validate_signal

__all__ = [
    "AnalyticsStore", "canonical_json", "compute_run_params_hash",
    "ATTR_SCHEMA_VERSION", "Bar", "Ctx", "MarketReader", "Meta",
    "SqliteMarketReader", "SymbolAttr",
    "DataError", "EnvError", "ExitCode", "QuantError",
    "ModuleBase", "ModuleConfig", "load_module_yaml",
    "VALID_PREFIX", "Signal", "validate_signal",
]
