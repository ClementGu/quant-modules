"""Signal dataclass + 校验 + 模块级参数指纹（详设 v3.2.2 §3.2 / 协议 v2.5 §6）。

sig 表 15 列与 Signal 14 字段的逐字段映射以 field_contract.yaml 为准；
run_id 由 write_signals 传入，其余 14 列与 Signal 字段对齐。
"""

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Mapping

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
    params_hash: str        # 模块级：sha256(canonical_json(params))，标识产生该信号的参数版本
    ttl_days: int           # >=1
    tags: list[str]
    as_of: str | None = None
    inputs_hash: str | None = None
    trace: list[dict] | None = None


def canonical_json(obj) -> str:
    """键按字典序排序、紧凑 JSON（无多余空白，ensure_ascii=True 统一）。

    G1/C-v3.2-8：module_params_hash 与 run_params_hash 用同一序列化器（§3.2 / §3.5）。
    """
    return json.dumps(obj, sort_keys=True, ensure_ascii=True, separators=(",", ":"))


def module_params_hash(params: Mapping) -> str:
    """模块级参数指纹 = sha256(canonical_json(params))。

    G1 收口：全仓唯一实现，模块实现与 selector 只调用、不得自算（改算法=改这一处）。
    """
    return hashlib.sha256(canonical_json(params).encode("utf-8")).hexdigest()


def is_valid_date(s) -> bool:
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
    非 hashable 输入（如 list 作 market/direction）不抛 TypeError，按校验失败处理。
    """
    errors = []

    if not isinstance(s.market, str) or s.market not in VALID_MARKETS:
        errors.append(f"market must be one of {sorted(VALID_MARKETS)}, got {s.market!r}")
    elif isinstance(s.code, str) and len(s.code) >= 2:
        prefix = s.code[:2]
        if prefix not in VALID_PREFIX[s.market]:
            errors.append(
                f"code_market_mismatch: code {s.code!r} prefix {prefix!r} "
                f"not in {sorted(VALID_PREFIX[s.market])} for market {s.market!r}"
            )
    else:
        errors.append(f"code must be a string with >= 2 chars, got {s.code!r}")

    if not _in_01(s.score):
        errors.append(f"score must be in [0,1], got {s.score!r}")

    if not _in_01(s.confidence):
        errors.append(f"confidence must be in [0,1], got {s.confidence!r}")

    if not isinstance(s.direction, str) or s.direction not in VALID_DIRECTIONS:
        errors.append(f"direction must be one of {sorted(VALID_DIRECTIONS)}, got {s.direction!r}")

    if isinstance(s.ttl_days, bool) or not isinstance(s.ttl_days, int) or s.ttl_days < 1:
        errors.append(f"ttl_days must be >= 1, got {s.ttl_days!r}")

    if not isinstance(s.params_hash, str) or not s.params_hash:
        errors.append("params_hash must be a non-empty string")

    if not is_valid_date(s.date):
        errors.append(f"date must be a valid YYYY-MM-DD date, got {s.date!r}")

    if s.as_of is not None and not is_valid_date(s.as_of):
        errors.append(f"as_of must be a valid YYYY-MM-DD date, got {s.as_of!r}")

    return errors
