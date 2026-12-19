"""cost profile 加载 + 只增不改选择（第4单 v2.1 §7.1）。

费率不写死在本模块（selfcheck 拟新增 cost 费率字面量拦截）；profile 是单一真相源。
选择规则：按 exec_date 取 effective_from ≤ exec_date 中最新的一版（字典序即时间序）。
"""

import os
import re

from core.errors import EnvError

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MODES = ("none", "vol_scaled")


def _valid_date(s):
    if not isinstance(s, str) or not _DATE_RE.match(s):
        return False
    from datetime import date
    try:
        date.fromisoformat(s)
        return True
    except ValueError:
        return False


def validate_profile(data, path):
    """校验单份 profile dict；非法 → EnvError(2) cost_profile_invalid:<路径>。"""
    def bad(msg):
        raise EnvError(f"cost_profile_invalid:{path} {msg}")

    if not isinstance(data, dict):
        bad("顶层必须为 mapping")
    for k in ("version", "effective_from", "commission", "stamp_tax", "transfer_fee", "slippage"):
        if k not in data:
            bad(f"缺字段 {k}")
    # 门禁 P1：version 不再只查存在——未知大版本可能带不兼容 schema，
    # 静默按新字段读会算错费用；本实现只认 version==1。
    if isinstance(data["version"], bool) or data["version"] != 1:   # 门禁 N1：True==1 陷阱同法排除
        bad(f"version 不受支持（本实现只认 1）: {data['version']!r}")
    if not _valid_date(data["effective_from"]):
        bad(f"effective_from 非 YYYY-MM-DD: {data['effective_from']!r}")

    comm = data["commission"]
    if not isinstance(comm, dict):
        bad("commission 必须为 mapping")
    r = comm.get("rate")
    if isinstance(r, bool) or not isinstance(r, (int, float)) or not (0 < r < 1):
        bad(f"commission.rate 必须为 (0,1) 数值，got {r!r}")
    mf = comm.get("min_fee_cents")
    if isinstance(mf, bool) or not isinstance(mf, int) or mf < 0:
        bad(f"commission.min_fee_cents 必须为非负整数，got {mf!r}")

    st = data["stamp_tax"]
    if not isinstance(st, dict) or "sell_rate" not in st:
        bad("stamp_tax.sell_rate 必须存在（可为 null）")
    if st["sell_rate"] is not None:
        sr = st["sell_rate"]
        if isinstance(sr, bool) or not isinstance(sr, (int, float)) or not (0 <= sr < 1):
            bad(f"stamp_tax.sell_rate 必须为 [0,1) 数值或 null，got {sr!r}")

    tf = data["transfer_fee"]
    if not isinstance(tf, dict) or "rate" not in tf:
        bad("transfer_fee.rate 必须存在（可为 null）")
    if tf["rate"] is not None:
        tr = tf["rate"]
        if isinstance(tr, bool) or not isinstance(tr, (int, float)) or not (0 <= tr < 1):
            bad(f"transfer_fee.rate 必须为 [0,1) 数值或 null，got {tr!r}")

    sl = data["slippage"]
    if not isinstance(sl, dict) or sl.get("mode") not in _MODES:
        bad(f"slippage.mode 必须 ∈ {_MODES}，got {sl.get('mode')!r}")
    tiers = sl.get("tiers", [])
    if not isinstance(tiers, list):
        bad("slippage.tiers 必须为列表")
    # 门禁 #13：vol_scaled 无档位 → compute 出 None 但 cost_complete=True，
    # 「完整却算不出」自相矛盾 → 校验期即拒绝（none 模式允许空档）。
    if sl["mode"] == "vol_scaled" and not tiers:
        bad("slippage.mode=vol_scaled 必须提供非空 tiers（cost_complete 与可算性一致）")
    for i, t in enumerate(tiers):
        if not isinstance(t, dict):
            bad(f"slippage.tiers[{i}] 必须为 mapping")
        for kk in ("max_amount_cents", "bps"):
            v = t.get(kk)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
                bad(f"slippage.tiers[{i}].{kk} 必须为非负数值")
    return data


def cost_complete(profile) -> bool:
    """§7.3：stamp_tax / transfer_fee 已知且 slippage.mode != none 才算完整。"""
    return (profile["stamp_tax"].get("sell_rate") is not None
            and profile["transfer_fee"].get("rate") is not None
            and profile["slippage"].get("mode") != "none")


def load_profiles(cost_dir):
    """加载 cost_dir 下全部 cost_profile*.yaml；返回 [(effective_from, path, data, sha256)]，升序。"""
    import hashlib
    import yaml

    # 门禁 #2：目录缺失/非目录 → EnvError 契约，不放行裸 FileNotFoundError
    try:
        names = os.listdir(cost_dir)
    except OSError as e:
        raise EnvError(f"cost_profile_missing:{cost_dir} 目录不可读: {e}") from e
    paths = sorted(p for p in names
                   if p.startswith("cost_profile") and p.endswith(".yaml"))
    if not paths:
        raise EnvError(f"cost_profile_missing:{cost_dir} 无任何 cost_profile*.yaml")
    out = []
    seen_from = set()
    for name in paths:
        p = os.path.join(cost_dir, name)
        with open(p, "rb") as f:
            raw = f.read()
        try:
            data = yaml.safe_load(raw.decode("utf-8"))
        except UnicodeDecodeError as e:   # 门禁 P2：非 UTF-8 不得逃逸裸异常
            raise EnvError(f"cost_profile_invalid:{p} 非 UTF-8: {e}") from e
        except yaml.YAMLError as e:
            raise EnvError(f"cost_profile_invalid:{p} 解析失败: {e}") from e
        validate_profile(data, p)
        ef = data["effective_from"]
        if ef in seen_from:
            raise EnvError(f"cost_profile_invalid:{p} effective_from 重复: {ef}（只增不改要求唯一）")
        seen_from.add(ef)
        out.append((ef, p, data, hashlib.sha256(raw).hexdigest()))
    out.sort(key=lambda x: x[0])
    return out


def select_profile(profiles, exec_date):
    """按 exec_date 取 effective_from ≤ exec_date 的最新一版；无覆盖 → EnvError(2)。"""
    if not _valid_date(exec_date):
        raise EnvError(f"cost_profile_invalid: exec_date 非日期 {exec_date!r}")
    # 门禁 #14：不依赖调用方传入顺序——就地按 effective_from 升序选取
    chosen = None
    for ef, path, data, sha in sorted(profiles, key=lambda x: x[0]):
        if ef <= exec_date:
            chosen = (ef, path, data, sha)
    if chosen is None:
        raise EnvError(f"cost_profile_uncovered: 无 effective_from ≤ {exec_date} 的 profile（只增不改，不回退猜测）")
    return chosen
