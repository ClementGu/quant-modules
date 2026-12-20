"""单笔费用公式（第4单 v2.1 §7.2，分币、round_half_up）。

- commission = max(round_half_up(gross × rate), min_fee_cents)，双边
- stamp_tax  = 仅卖出 gross × sell_rate；买入为 0；rate 为 null → None（不完整）
- transfer   = round_half_up(gross × rate)，双边；null → None
- slippage   = mode none → 0；vol_scaled 按 gross 落档取 bps；独立费用行，不改成交价
- 滑点建模为独立费用列（bt_trade.slippage_cents），price 恒等于撮合开盘价（§7.2）
费率一律来自 profile，本模块不写任何费率数值字面量。
"""

from decimal import Decimal, ROUND_HALF_UP

from core.errors import DataError


def round_half_up(x):
    """ROUND_HALF_UP（.5 进位）取整到分（int cents），避免银行家舍入。

    门禁 #1：不提供 digits——金额口径恒为分；此前 digits>0 路径
    int() 截断小数，属误用诱导面，直接移除（无调用方使用）。
    """
    return int(Decimal(str(x)).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _slippage_bps(tiers, gross_cents):
    """vol_scaled 分档：按 max_amount_cents 升序，取首个 gross ≤ 上限档；
    超过全部上限取末档（最大档）。tiers 已在 profile 校验非负。"""
    if not tiers:
        return None
    ordered = sorted(tiers, key=lambda t: t["max_amount_cents"])
    for t in ordered:
        if gross_cents <= t["max_amount_cents"]:
            return t["bps"]
    return ordered[-1]["bps"]


def compute_fees(qty, price, side, profile):
    """返回各费用分量（分币 int；未知项 None）。side ∈ {'buy','sell'}。"""
    if side not in ("buy", "sell"):
        raise DataError(f"fee_side_invalid: side 必须为 buy|sell，got {side!r}")
    if qty <= 0:
        raise DataError(f"fee_qty_invalid: qty 必须 > 0，got {qty!r}")

    gross = round_half_up(Decimal(str(qty)) * Decimal(str(price)) * 100)

    comm = profile["commission"]
    commission = max(round_half_up(Decimal(gross) * Decimal(str(comm["rate"]))),
                     comm["min_fee_cents"])

    st_rate = profile["stamp_tax"].get("sell_rate")
    if side == "sell":
        stamp_tax = None if st_rate is None else round_half_up(Decimal(gross) * Decimal(str(st_rate)))
    else:
        stamp_tax = 0  # 买入无印花税（定值 0，非费率项）

    tf_rate = profile["transfer_fee"].get("rate")
    transfer = None if tf_rate is None else round_half_up(Decimal(gross) * Decimal(str(tf_rate)))

    sl = profile["slippage"]
    if sl["mode"] == "none":
        slippage = 0
    else:
        bps = _slippage_bps(sl.get("tiers", []), gross)
        slippage = None if bps is None else round_half_up(Decimal(gross) * Decimal(str(bps)) / 10000)

    known = [v for v in (commission, stamp_tax, transfer, slippage) if v is not None]
    fee_total = sum(known) if all(v is not None for v in (commission, stamp_tax, transfer, slippage)) else None

    return {
        "gross_cents": gross,
        "commission_cents": commission,
        "stamp_tax_cents": stamp_tax,
        "transfer_fee_cents": transfer,
        "slippage_cents": slippage,
        "fee_total_cents": fee_total,   # 任一分量缺失 → None（不冒充完整成本）
    }
