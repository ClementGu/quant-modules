"""feed.yaml 加载与 schema 校验（第4单 v2.1 §6.2）。

错误语义（§8）：
- 缺文件 / 解析失败 / 缺字段 / 类型错 / stitch_policy 非 no_stitch
  → EnvError(2) feed_config_invalid:<路径或字段>
- 凭据值出现在配置里（V18 裁定）→ EnvError(2) feed_credential_inline
凭据只允许 `credential_ref` 引用名；真实值经环境变量/SecretRef 在运行时取，不落盘。
"""

import os
import re

from core.errors import EnvError

# 凭据值禁入清单（键名命中且带非空值即 fail-closed；credential_ref 是唯一合法引用键）
_CRED_KEY_RE = re.compile(
    r"(token|api[-_]?key|apikey|secret|password|passwd|access[-_]?key|accesskey|"
    r"credential$|credentials$)",
    re.IGNORECASE,
)
_ALLOWED_CRED_REF = "credential_ref"

_SOURCE_REQUIRED = [
    "provider", "priority", "freq_support", "rate_limit", "timeout_ms",
    "retry", "field_map", "license", "clock_source", "bar_close_policy",
    "stitch_policy",
]
_FEED_REQUIRED = ["feed", "sources"]


def _fail(path, detail):
    raise EnvError(f"feed_config_invalid:{path} {detail}")


def _require_str(data, key, where, path):
    v = data.get(key)
    if not isinstance(v, str) or not v:
        _fail(path, f"{where}.{key} 必须为非空字符串，got {v!r}")
    return v


def _require_int(data, key, where, path, minimum=None):
    v = data.get(key)
    if isinstance(v, bool) or not isinstance(v, int):
        _fail(path, f"{where}.{key} 必须为整数，got {v!r}")
    if minimum is not None and v < minimum:
        _fail(path, f"{where}.{key} 必须 >= {minimum}，got {v!r}")
    return v


def _check_credential_inline(source, idx, path, where="", label=None):
    """V18：任何凭据形态的键出现值本身 → feed_credential_inline。

    门禁 #8 两点收口：
    (1) 递归进子 mapping（license.token 之类嵌套键同样拦截）；
    (2) 空值判定用 is/== 显式三分（None / False / 空串），不再用
        `v not in (None, "", False)` —— 那会把 0/0.0 与 False 混同放行。
    `credential_ref` 仅在源顶层是唯一放行引用键；嵌套层出现凭据名键一律拒绝。
    """
    for k, v in source.items():
        sub = f"{where}.{k}" if where else k
        if not where and k == _ALLOWED_CRED_REF:
            if not isinstance(v, str) or not v:
                # 门禁23#11（medium，M11）：_base 已含 .credential_ref 再拼一次会产出
                # `sources[0].credential_ref.credential_ref`；前缀一次成形。
                _pfx = label if label is not None else ("" if idx < 0 else f"sources[{idx}]")
                _fail(path, f"{_pfx + '.' if _pfx else ''}credential_ref 引用名必须为非空字符串")
            continue
        # 门禁 P39：凭据键名判定先行——非空容器（dict/list）值同样拒绝，堵住
        # `token: {value: "x"}` 递归绕过；list 元素递归扫描（headers: [{token: …}]）。
        # 门禁21#1(L1)：P40 复用本函数扫 feeds 顶层时 idx 是 feed 下标，
        # 报 sources[i] 会把操作员指向不存在的位置——由调用方显式给 label。
        where_label = "文档级" if idx < 0 else (label or f"sources[{idx}]")
        if _CRED_KEY_RE.search(str(k)):
            empty = (v is None or v is False or v == ""
                     or (isinstance(v, (dict, list, tuple)) and len(v) == 0))
            if not empty:
                raise EnvError(
                    f"feed_credential_inline: {where_label} 键 {sub!r} 疑似凭据值直接入库，"
                    "只允许 credential_ref 引用（凭据经环境变量/SecretRef 运行时获取）"
                )
            continue
        if isinstance(v, dict):
            _check_credential_inline(v, idx, path, where=sub, label=label)
            continue
        if isinstance(v, (list, tuple)):
            for i2, item in enumerate(v):
                if isinstance(item, dict):
                    _check_credential_inline(item, idx, path, where=f"{sub}[{i2}]", label=label)


def _validate_source(source, idx, path):
    if not isinstance(source, dict):
        _fail(path, f"sources[{idx}] 必须为 mapping")
    _check_credential_inline(source, idx, path)
    # 门禁 #6：_SOURCE_REQUIRED 从死常量变为权威缺字段清单（后续逐项校验
    # 是其类型化细化，二者同源于此列表，不会再漂移）
    for k in _SOURCE_REQUIRED:
        if k not in source:
            _fail(path, f"sources[{idx}] 缺字段 {k}")
    provider = _require_str(source, "provider", f"sources[{idx}]", path)
    _require_int(source, "priority", f"sources[{idx}]", path, minimum=1)
    fs = source.get("freq_support")
    if not isinstance(fs, list) or not fs or not all(isinstance(x, str) and x for x in fs):
        _fail(path, f"sources[{idx}].freq_support 必须为非空字符串数组")
    rl = source.get("rate_limit")
    if not isinstance(rl, dict):
        _fail(path, f"sources[{idx}].rate_limit 必须为 mapping")
    _require_int(rl, "per_minute", f"sources[{idx}].rate_limit", path, minimum=1)
    _require_int(rl, "burst", f"sources[{idx}].rate_limit", path, minimum=0)
    _require_int(source, "timeout_ms", f"sources[{idx}]", path, minimum=1)
    retry = source.get("retry")
    if not isinstance(retry, dict):
        _fail(path, f"sources[{idx}].retry 必须为 mapping")
    _require_int(retry, "max", f"sources[{idx}].retry", path, minimum=0)
    _require_int(retry, "backoff_ms", f"sources[{idx}].retry", path, minimum=0)
    fm = source.get("field_map")
    if not isinstance(fm, dict) or not fm:
        _fail(path, f"sources[{idx}].field_map 必须为非空 mapping")
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in fm.items()):
        _fail(path, f"sources[{idx}].field_map 键值都必须为字符串")
    lic = source.get("license")
    if not isinstance(lic, dict):
        _fail(path, f"sources[{idx}].license 必须为 mapping")
    for lk in ("no_redistribute", "no_raw_display"):
        if lk in lic and not isinstance(lic[lk], bool):
            _fail(path, f"sources[{idx}].license.{lk} 必须为 bool")
    _require_str(source, "clock_source", f"sources[{idx}]", path)
    _require_str(source, "bar_close_policy", f"sources[{idx}]", path)
    sp = _require_str(source, "stitch_policy", f"sources[{idx}]", path)
    if sp != "no_stitch":
        _fail(path, f"sources[{idx}].stitch_policy 只接受 no_stitch（06 §3.3），got {sp!r}")
    for opt in ("unit_price", "month_cap"):
        if opt in source and source[opt] is not None:
            v = source[opt]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
                _fail(path, f"sources[{idx}].{opt} 必须为非负数或 null")
    return provider


def load_config(path):
    """加载并校验 feed.yaml，返回 dict；一切配置问题 EnvError(2)。"""
    import yaml

    if not os.path.isfile(path):
        raise EnvError(f"feed_config_invalid:{path} 文件缺失")
    try:
        with open(path, encoding="utf-8") as f:
            raw = f.read()
        data = yaml.safe_load(raw) or {}
    except (yaml.YAMLError, OSError, UnicodeDecodeError) as e:
        # 门禁 #9：权限 denied(OSError)、非 UTF-8(UnicodeDecodeError) 不得逃逸裸异常
        raise EnvError(f"feed_config_invalid:{path} 读取/解析失败: {type(e).__name__}: {e}") from e
    if not isinstance(data, dict):
        _fail(path, "顶层必须为 mapping")

    feeds = data.get("feeds")
    if not isinstance(feeds, list) or not feeds:
        _fail(path, "feeds 必须为非空列表")
    seen_feed = set()
    for i, feed in enumerate(feeds):
        if not isinstance(feed, dict):
            _fail(path, f"feeds[{i}] 必须为 mapping")
        for k in _FEED_REQUIRED:
            if k not in feed:
                _fail(path, f"feeds[{i}] 缺字段 {k}")
        name = _require_str(feed, "feed", f"feeds[{i}]", path)
        if name in seen_feed:
            _fail(path, f"feeds[{i}].feed 重名: {name!r}")
        seen_feed.add(name)
        sources = feed["sources"]
        if not isinstance(sources, list) or not sources:
            _fail(path, f"feeds[{i}].sources 必须为非空列表")
        providers = set()
        priorities = set()
        for j, src in enumerate(sources):
            provider = _validate_source(src, j, path)
            if provider in providers:
                _fail(path, f"feeds[{i}] provider 重名: {provider!r}")
            providers.add(provider)
            if src["priority"] in priorities:
                _fail(path, f"feeds[{i}] priority 重复: {src['priority']}")
            priorities.add(src["priority"])

    # 门禁 P40：V18 扫描范围扩到文档级——顶层与 feeds[i]（sources 之外）的凭据键同拦
    _check_credential_inline({k: v for k, v in data.items() if k != "feeds"}, -1, path)
    for i, feed in enumerate(feeds):
        _check_credential_inline({k: v for k, v in feed.items() if k != "sources"}, i, path,
                                 label=f"feeds[{i}]")

    degrade = data.get("degrade")
    if not isinstance(degrade, dict):
        _fail(path, "degrade 必须为 mapping")
    _require_int(degrade, "fail_threshold", "degrade", path, minimum=1)
    cb = _require_int(degrade, "cooling_base_min", "degrade", path, minimum=1)
    cm = _require_int(degrade, "cooling_max_min", "degrade", path, minimum=cb)
    tol = degrade.get("conflict_tolerance_pct")
    if isinstance(tol, bool) or not isinstance(tol, (int, float)) or not (0 < tol < 1):
        _fail(path, f"degrade.conflict_tolerance_pct 必须为 (0,1) 数值，got {tol!r}")

    return data
