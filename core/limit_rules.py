"""limit_rules.yaml 加载 / 哈希 / 命中解析（详设 v3.2.6 §9；v3.2.10 门禁提示：日期归一 / 重复拒绝 / 确定性 tie-break）。"""

import datetime
import hashlib
import re

from .errors import DataError, EnvError

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _norm_date(value, field, idx, path) -> str:
    """日期字段归一为 'YYYY-MM-DD' 字符串：接受字符串或 YAML 隐式解析出的 datetime.date，
    其余（int/None/非法格式）→ EnvError。归一后 resolve_limit_pct 才能做字符串比较。"""
    if not isinstance(value, str) and hasattr(value, "isoformat"):  # datetime.date / datetime.datetime
        value = value.isoformat()[:10]
    if not isinstance(value, str) or not _DATE_RE.match(value):
        raise EnvError(f"limit_rules.yaml 规则[{idx}] {field} 非法（须 YYYY-MM-DD）: {value!r}: {path}")
    try:  # 形状对但不存在的日期（2026-02-30 / 2026-13-45）同样拒绝
        datetime.date.fromisoformat(value)
    except ValueError:
        raise EnvError(f"limit_rules.yaml 规则[{idx}] {field} 不是合法日期: {value!r}: {path}") from None
    return value


def load_limit_rules(path) -> dict:
    """加载 limit_rules.yaml；缺文件/解析失败/schema 非法 → EnvError(2)。返回 {version, rules}。

    校验项：①顶层 dict + rules 为 list；②每条为 dict 且含 board/effective_from/limit_pct；
    ③limit_pct 为 (0,1) 内数值；④effective_from/effective_to 归一为 'YYYY-MM-DD' 字符串，
      且 effective_to >= effective_from；⑤同一 (board, is_st 档, effective_from) 不得重复（歧义规则拒绝）。
    """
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
    seen = {}
    for i, r in enumerate(data["rules"]):
        if not isinstance(r, dict):
            raise EnvError(f"limit_rules.yaml 规则[{i}] 非 dict: {path}")
        for k in ("board", "effective_from", "limit_pct"):
            if k not in r:
                raise EnvError(f"limit_rules.yaml 规则[{i}] 缺字段 {k}: {path}")
        lp = r["limit_pct"]
        if isinstance(lp, bool) or not isinstance(lp, (int, float)) or not (0 < lp < 1):
            raise EnvError(f"limit_rules.yaml 规则[{i}] limit_pct 非法（须 0<pct<1）: {lp!r}")
        r["effective_from"] = _norm_date(r["effective_from"], "effective_from", i, path)
        if r.get("effective_to") is not None:
            r["effective_to"] = _norm_date(r["effective_to"], "effective_to", i, path)
            if r["effective_to"] < r["effective_from"]:
                raise EnvError(
                    f"limit_rules.yaml 规则[{i}] effective_to {r['effective_to']} 早于 effective_from {r['effective_from']}")
        key = (r["board"], None if r.get("is_st") is None else bool(r["is_st"]), r["effective_from"])
        if key in seen:
            raise EnvError(
                f"limit_rules.yaml 规则[{i}] 与规则[{seen[key]}] 重复（board/is_st/effective_from 同为 {key}），命中歧义")
        seen[key] = i
    return data


def limit_rules_hash(raw_bytes) -> str:
    """limit_rules_hash = sha256(file_bytes)（对文件原始字节，不做规范化，§9）。"""
    return hashlib.sha256(raw_bytes).hexdigest()


def resolve_limit_pct(rules, board, is_st, date) -> float:
    """按 board + is_st + date 命中 effective_from/effective_to；命中多条取 effective_from 最大者。

    C-v3.2.10（确定性 tie-break）：effective_from 相同时优先 is_st 精确匹配的规则，其次通配
    （is_st: null）；再相同则按规则文件顺序取后者。结果与规则书写顺序无关。
    """
    candidates = []
    for i, r in enumerate(rules):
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
        specificity = 1 if r_st is not None else 0
        candidates.append((ef, specificity, i, float(r["limit_pct"])))
    if not candidates:
        raise DataError(f"limit_rules 无匹配: board={board} is_st={is_st} date={date}")
    candidates.sort(key=lambda x: (x[0], x[1], x[2]))
    return candidates[-1][3]
