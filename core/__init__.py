"""quant-modules core 基础层（详设 v3.2.2 §3）。"""

from .analytics import AnalyticsStore, compute_run_params_hash
from .context import (
    ATTR_SCHEMA_VERSION,
    Bar,
    Ctx,
    MarketReader,
    Meta,
    SqliteMarketReader,
    SymbolAttr,
    system_now,
)
from .errors import DataError, EnvError, ExitCode, QuantError
from .module import ModuleBase, ModuleConfig, load_module_yaml
from .signal import (
    VALID_PREFIX,
    Signal,
    canonical_json,
    module_params_hash,
    validate_signal,
)

__all__ = [
    "AnalyticsStore", "compute_run_params_hash",
    "ATTR_SCHEMA_VERSION", "Bar", "Ctx", "MarketReader", "Meta",
    "SqliteMarketReader", "SymbolAttr", "system_now",
    "DataError", "EnvError", "ExitCode", "QuantError",
    "ModuleBase", "ModuleConfig", "load_module_yaml",
    "VALID_PREFIX", "Signal", "canonical_json", "module_params_hash", "validate_signal",
]
