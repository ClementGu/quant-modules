"""limit_rules.yaml 加载 / 哈希 / 命中解析（详设 v3.2.6 §9）。"""

import hashlib

from .errors import DataError, EnvError


def load_limit_rules(path) -> dict:
    """加载 limit_rules.yaml；缺文件/解析失败/schema 非法 → EnvError(2)。返回 {version, rules}。"""
    import yaml
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError as e:
        raise EnvError(f"limit_rules.yaml 缺失或不可读: {path}: {e}") from e
    try:
        data = yaml.safe_load(raw.decode("utf-8"))
    except Exception as e:
        raise EnvError(f"limit_rules.yaml 解析失败: {path}: {e}") from e
    if not isinstance(data, dict) or not isinstance(data.get("rules"), list):
        raise EnvError(f"limit_rules.yaml schema 非法: {path}")
    for i, r in enumerate(data["rules"]):
        if not isinstance(r, dict):
            raise EnvError(f"limit_rules.yaml 规则[{i}] 非 dict: {path}")
        for k in ("board", "effective_from", "limit_pct"):
            if k not in r:
                raise EnvError(f"limit_rules.yaml 规则[{i}] 缺字段 {k}: {path}")
        lp = r["limit_pct"]
        if isinstance(lp, bool) or not isinstance(lp, (int, float)) or not (0 < lp < 1):
            raise EnvError(f"limit_rules.yaml 规则[{i}] limit_pct 非法（须 0<pct<1）: {lp!r}")
    return data


def limit_rules_hash(raw_bytes) -> str:
    """limit_rules_hash = sha256(file_bytes)（对文件原始字节，不做规范化，§9）。"""
    return hashlib.sha256(raw_bytes).hexdigest()


def resolve_limit_pct(rules, board, is_st, date) -> float:
    """按 board + is_st + date 命中 effective_from/effective_to；命中多条取 effective_from 最大者。"""
    candidates = []
    for r in rules:
        if r.get("board") != board:
            continue
        r_st = r.get("is_st")
        if r_st is not None and bool(r_st) != bool(is_st):
            continue
        ef = r.get("effective_from")
        et = r.get("effective_to")
        if ef is None or ef > date:
            continue
        if et is not None and date > et:
            continue
        candidates.append((ef, float(r["limit_pct"])))
    if not candidates:
        raise DataError(f"limit_rules 无匹配: board={board} is_st={is_st} date={date}")
    candidates.sort(key=lambda x: x[0])
    return candidates[-1][1]
