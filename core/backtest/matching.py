"""回测撮合规则 M1~M10（第4单设计 v2.2 §3.3）。纯函数，不读库、不写库。

悲观侧原则：无法判定能否成交时，一律取对策略更不利的一侧（拒绝或如实标注）。
"""

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

SUPPORTED_BOARDS = ("main", "gem")

REJECT_BUY_LIMIT_UP = "buy_limit_up_locked"
REJECT_SELL_LIMIT_DOWN = "sell_limit_down_locked"
REJECT_NO_BAR = "no_bar_on_exec_day"
REJECT_BELOW_MIN_LOT = "below_min_lot"
REJECT_BOARD = "board_not_supported"


def round_price(value, digits=2):
    """价格四舍五入（.5 进位），避免银行家舍入；默认到分。"""
    return float(Decimal(str(value)).quantize(Decimal(10) ** -digits, rounding=ROUND_HALF_UP))


def amount_cents(qty, price) -> int:
    """M9：成交额 = 数量 × 价格 × 100，四舍五入到分（整数分）。用 Decimal 避免浮点误差。"""
    return int((Decimal(qty) * Decimal(str(price)) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def limit_prices(prev_close, limit_pct):
    """M1：涨停价 / 跌停价 = 前收盘 × (1 ± 幅度)，四舍五入到分。"""
    up = (Decimal(str(prev_close)) * (1 + Decimal(str(limit_pct)))).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP)
    down = (Decimal(str(prev_close)) * (1 - Decimal(str(limit_pct)))).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP)
    return float(up), float(down)


def fill_reject_reason(side, bar_e, limit_up, limit_down):
    """M3/M4/M5：只看开盘价。可成交返回 None，否则返回拒绝原因。

    买入：有成交量且开盘价低于涨停价；卖出：有成交量且开盘价高于跌停价。
    bar_e 为 None（执行日无 bar）→ no_bar_on_exec_day。
    """
    if bar_e is None:
        return REJECT_NO_BAR
    if not bar_e.volume or bar_e.volume <= 0:
        return REJECT_BUY_LIMIT_UP if side == "buy" else REJECT_SELL_LIMIT_DOWN
    if side == "buy" and not bar_e.open < limit_up:
        return REJECT_BUY_LIMIT_UP
    if side == "sell" and not bar_e.open > limit_down:
        return REJECT_SELL_LIMIT_DOWN
    return None


@dataclass(frozen=True)
class Sizing:
    position_pct: float
    max_positions: int
    lot_size: int
    max_order_amount_cents: int
    participation_max: float


def order_qty(sizing: Sizing, cash_cents, equity_prev_cents, price, bar_amount_cents):
    """M7：买入数量 = 先按仓位比例算，再按单笔上限与参与度上限压低，向下取整到整手。返回 0 表示不足一手。"""
    from decimal import Decimal
    unit_cents = Decimal(str(price)) * 100          # 门禁 P14：金额路径统一 Decimal
    if unit_cents <= 0:
        return 0
    budget = min(Decimal(cash_cents), Decimal(str(equity_prev_cents)) * Decimal(str(sizing.position_pct)))
    cap = min(Decimal(sizing.max_order_amount_cents),
              Decimal(str(bar_amount_cents)) * Decimal(str(sizing.participation_max)))
    qty = int(min(budget, cap) // unit_cents)
    return max(qty, 0) // sizing.lot_size * sizing.lot_size
