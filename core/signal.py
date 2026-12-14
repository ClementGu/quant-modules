"""Signal dataclass + 校验（详设 v3.1 §3.2 / 协议 v2.3 §6）。

sig 表 15 列与 Signal 14 字段的逐字段映射以 field_contract.yaml 为准；
run_id 由 write_signals 传入，其余 14 列与 Signal 字段对齐。
"""

import re
from dataclasses import dataclass

VALID_MARKETS = {"sh", "sz", "bj"}
VALID_DIRECTIONS = {"long", "short", "observe"}
# 两位前缀白名单（兜底；基线从 meta_symbol 取）：sh{60,68} / sz{00,30} / bj{92}
VALID_PREFIX = {"sh": {"60", "68"}, "sz": {"00", "30"}, "bj": {"92"}}

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass(frozen=True)
class Signal:
    market: str
    code: str
    date: str
    direction: str          # long|short|observe
    score: float
    confidence: float       # [0,1]
    reason: str
    module_id: str
    params_hash: str        # 模块级：sha256(canonical_yaml(module.params))
    ttl_days: int           # >=1
    tags: list[str]
    as_of: str | None = None
    inputs_hash: str | None = None
    trace: list[dict] | None = None


def _is_valid_date(s) -> bool:
    if not isinstance(s, str) or not _DATE_RE.match(s):
        return False
    from datetime import date
    try:
        date.fromisoformat(s)
        return True
    except ValueError:
        return False


def _in_01(v) -> bool:
    if isinstance(v, bool):
        return False
    if not isinstance(v, (int, float)):
        return False
    return 0.0 <= v <= 1.0


def validate_signal(s: Signal) -> list[str]:
    """返回错误列表；空列表=通过。落库前调用，失败即拒收。

    逐项校验：market / code[:2] 前缀 / score / confidence / direction /
    ttl_days / params_hash 非空 / date / as_of 合法。
    """
    errors = []

    if s.market not in VALID_MARKETS:
        errors.append(f"market must be one of {sorted(VALID_MARKETS)}, got {s.market!r}")
    else:
        prefix = s.code[:2] if isinstance(s.code, str) and len(s.code) >= 2 else ""
        if prefix not in VALID_PREFIX[s.market]:
            errors.append(
                f"code_market_mismatch: code {s.code!r} prefix {prefix!r} "
                f"not in {sorted(VALID_PREFIX[s.market])} for market {s.market!r}"
            )

    if not _in_01(s.score):
        errors.append(f"score must be in [0,1], got {s.score!r}")

    if not _in_01(s.confidence):
        errors.append(f"confidence must be in [0,1], got {s.confidence!r}")

    if s.direction not in VALID_DIRECTIONS:
        errors.append(f"direction must be one of {sorted(VALID_DIRECTIONS)}, got {s.direction!r}")

    if isinstance(s.ttl_days, bool) or not isinstance(s.ttl_days, int) or s.ttl_days < 1:
        errors.append(f"ttl_days must be >= 1, got {s.ttl_days!r}")

    if not isinstance(s.params_hash, str) or not s.params_hash:
        errors.append("params_hash must be a non-empty string")

    if not _is_valid_date(s.date):
        errors.append(f"date must be a valid YYYY-MM-DD date, got {s.date!r}")

    if s.as_of is not None and not _is_valid_date(s.as_of):
        errors.append(f"as_of must be a valid YYYY-MM-DD date, got {s.as_of!r}")

    return errors
