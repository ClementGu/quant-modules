"""持仓快照加载与规范化（第4单设计 v2.4 §4.3 / V19·V20）。

无账户接口期间，持仓与资金由人工确认后维护（06 §12 A2）。本模块只做
加载 / 校验 / 规范化 / positions_hash，不做任何交易语义。

错误语义（§4.3 钉死）：
- 文件缺失 → EnvError(2) positions_missing
- 内容非法（结构 / buy_date 晚于 as_of / qty ≤ 0 等）→ DataError(1) positions_invalid
"""

import math
import os
import re

from core.errors import DataError, EnvError
from core.signal import VALID_MARKETS, is_valid_date
from core.positions_hash import positions_hash as _positions_hash


def load_positions(path):
    """返回规范化 dict：{as_of, capital_cents, positions:[{market,code,qty,buy_date,buy_price}], hash}。"""
    if not os.path.isfile(path):
        raise EnvError(f"positions_missing:{path}")
    import yaml
    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except OSError as e:
        raise EnvError(f"positions_missing:{path} 不可读: {e}") from e
    except (yaml.YAMLError, UnicodeDecodeError) as e:
        raise DataError(f"positions_invalid:{path} 解析失败: {e}") from e
    return normalize_positions(data, where=path)


def normalize_positions(data, where=""):
    """结构校验 + 规范化；一切内容问题 DataError(1) positions_invalid。"""
    def bad(msg):
        raise DataError(f"positions_invalid:{where} {msg}")

    if not isinstance(data, dict):
        bad("顶层必须为 mapping")
    for k in ("as_of", "capital_cents", "positions"):
        if k not in data:
            bad(f"缺字段 {k}")
    import datetime as _dt
    def _iso_day(v, what):
        if isinstance(v, (_dt.date, _dt.datetime)):
            # 门禁26#15/#16：datetime.isoformat 产 19+ 字符，会在下方 10 长守卫被误拒
            # ——对象归一时直接截日（注释承诺的「仍是规范形」在这里成立）
            v = v.isoformat()[:10]
        if not isinstance(v, str) or not v:
            bad(f"{what} 必须为日期串，got {v!r}")
        # 门禁23#4（low，L4）："2026-12-17junk" 截断后被接受——字符串输入必须
        # 逐字规范（date/datetime 对象 isoformat 后截 10 位仍是规范形）。
        if isinstance(v, str) and len(v) != 10:
            bad(f"{what} 长度须为 10（YYYY-MM-DD），got {v!r}")
        v = str(v)[:10]
        # 门禁21#9：3.11+ 的 fromisoformat 接受基本格式 20261217/周序数形，
        # 非规范串会让 buy_date>as_of 的字典序比较失效——统一走 is_valid_date
        if not is_valid_date(v):
            bad(f"{what} 非合法 ISO 日期(YYYY-MM-DD): {v!r}")
        return v
    as_of = _iso_day(data["as_of"], "as_of")
    cap = data["capital_cents"]
    if isinstance(cap, bool) or not isinstance(cap, int) or cap < 0:
        bad(f"capital_cents 必须为非负整数（分），got {cap!r}")
    rows = data["positions"]
    if not isinstance(rows, list):
        bad("positions 必须为列表")
    out = []
    seen = set()
    for i, r in enumerate(rows):
        if not isinstance(r, dict):
            bad(f"positions[{i}] 必须为 mapping")
        for k in ("market", "code", "qty", "buy_date", "buy_price"):
            if k not in r:
                bad(f"positions[{i}] 缺字段 {k}")
        qty = r["qty"]
        if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
            bad(f"positions[{i}].qty 必须为正整数，got {qty!r}")
        buy_date = _iso_day(r["buy_date"], f"positions[{i}].buy_date")
        if buy_date > as_of:
            bad(f"positions[{i}].buy_date {buy_date} 晚于 as_of {as_of}")
        price = r["buy_price"]
        if (isinstance(price, bool) or not isinstance(price, (int, float))
                or not math.isfinite(float(price)) or price <= 0):
            # 门禁 N11：nan/inf 此前过比较后被 compute_equity 里炸裸 ValueError
            bad(f"positions[{i}].buy_price 必须为有限正数，got {price!r}")
        mk, cd = r["market"], r["code"]
        # 门禁21#8：str() 强转会把 YAML 裸 000001（解析成 int 1）静默改写进
        # positions_hash/equity/闸门——标识符必须逐字符合法否则拒
        if not isinstance(mk, str) or mk not in VALID_MARKETS:
            bad(f"positions[{i}].market 必须为 {sorted(VALID_MARKETS)} 内字符串，got {mk!r}")
        # 门禁26#14（low，L14）：\d 匹配全角数字——６００００１ 曾过守卫，下游才迟拒
        if not isinstance(cd, str) or not re.fullmatch(r"[0-9]{6}", cd):
            bad(f"positions[{i}].code 必须为 6 位数字字符串（裸 000001 在 YAML 是 int），got {cd!r}")
        key = (mk, cd)
        if key in seen:
            bad(f"positions[{i}] 标的重复 {key}")
        seen.add(key)
        out.append({"market": key[0], "code": key[1], "qty": qty,
                    "buy_date": buy_date, "buy_price": float(price)})
    return {"as_of": as_of, "capital_cents": cap, "positions": out,
            "hash": _positions_hash(out)}
