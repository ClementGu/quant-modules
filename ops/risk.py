"""风控闸一 / 闸二（第4单设计 v2.4 §4.4 / §4.6）。

阈值一律来自 ops/risk.yaml（R1~R3 不写死代码）；授权（ops/auth.py）只能在
这组硬上限之内收紧、不能放宽（R8）。本模块无时钟调用（S14）：所有时间判定
由调用方注入 now / 交易日。
"""

import os

from core.errors import DataError, EnvError  # 门禁23#12：DataError 用于规则缺口 fail-closed
from core.limit_rules import resolve_limit_pct

_NUM = (int, float)

_RISK_REQUIRED = {
    "single_max_pct": (0, 1), "gross_max_pct": (0, 1),
    "max_orders_per_day": (1, None), "participation_max": (0, 1),
    "max_price_deviation_pct": (0, 1), "confirm_window_s": (1, None),
    "risk2_streak_break": (1, None), "cooldown_min": (1, None),
    "intent_ttl_days": (1, None),
}


def load_risk(path):
    """加载并校验 risk.yaml；缺文件/非法 → EnvError(2) risk_config_invalid（§8）。"""
    if not os.path.isfile(path):
        raise EnvError(f"risk_config_invalid:{path} 文件缺失")
    import yaml
    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except (OSError, yaml.YAMLError, UnicodeDecodeError) as e:
        raise EnvError(f"risk_config_invalid:{path} 读取/解析失败: {type(e).__name__}: {e}") from e
    if not isinstance(data, dict):
        raise EnvError(f"risk_config_invalid:{path} 顶层必须为 mapping")
    import math
    # 门禁23#2（low，L2）：整数语义键收小数会造成下游行为分叉（R3 直接比较 vs
    # int() 截断），加载期就要求非 bool 整数。
    _INT_KEYS = {"max_orders_per_day", "confirm_window_s", "risk2_streak_break",
                 "cooldown_min", "intent_ttl_days"}
    for k, (lo, hi) in _RISK_REQUIRED.items():
        v = data.get(k)
        if k in _INT_KEYS and isinstance(v, float) and v.is_integer():
            v = data[k] = int(v)
        if isinstance(v, bool) or not isinstance(v, _NUM) or not math.isfinite(float(v)):
            # 门禁 N8：nan/inf 与任何比较恒 False，此前全部静默过闸
            raise EnvError(f"risk_config_invalid:{path} {k} 必须为有限数值，got {v!r}")
        if lo is not None and v < lo:
            raise EnvError(f"risk_config_invalid:{path} {k} 必须 >= {lo}，got {v!r}")
        if hi is not None and v >= hi:
            raise EnvError(f"risk_config_invalid:{path} {k} 必须 < {hi}，got {v!r}")
        if k in _INT_KEYS and not isinstance(v, int):
            raise EnvError(f"risk_config_invalid:{path} {k} 必须为整数，got {v!r}")
    profiles = data.get("profiles")
    if not isinstance(profiles, list) or not profiles or not all(isinstance(p, str) and p for p in profiles):
        raise EnvError(f"risk_config_invalid:{path} profiles 必须为非空字符串数组")
    if len(set(profiles)) != len(profiles):
        raise EnvError(f"risk_config_invalid:{path} profiles 重名")
    return data


def compute_equity(positions, last_closes):
    """equity = capital_cents + Σ(qty × last_close × 100)（§4.4，分币）。"""
    eq = int(positions["capital_cents"])
    for p in positions["positions"]:
        lc = last_closes.get((p["market"], p["code"]))
        eq += int(round(p["qty"] * float(lc if lc is not None else p["buy_price"]) * 100))
    return eq


def gate_one(intent, risk_cfg, positions, last_closes, grant, day_orders,
             board, meta_ok=True, is_trading_day=True):
    """执行 R1~R8，返回 (checks: dict[str,str], reject: str|None)。

    intent: OrderIntent；grant: 当日 ACTIVE auth_grant dict 或 None（per_order）；
    day_orders: 当日非 rejected/expired 意图数（R3）；board: meta_symbol.board。
    """
    checks = {}
    equity = compute_equity(positions, last_closes)
    amount = int(round(intent.qty * intent.ref_close * 100))

    def _last(p):   # 门禁 N20：键存在但值 None 时 .get 默认值不生效，float(None) 崩
        v = last_closes.get((p["market"], p["code"]))
        return float(v if v is not None else p["buy_price"])
    held_qty = sum(p["qty"] for p in positions["positions"]
                   if (p["market"], p["code"]) == (intent.market, intent.code))
    # 门禁#2（high）：卖出必须先约束 ≤ 持仓、再按「减仓后」口径过 R1/R2——
    # 原实现卖出仍按当前快照加计，超限存量票的止损/减被 single/gross_position_cap 误拒，
    # 与「风险递减操作应放行」的契约直接矛盾。
    if intent.side == "sell" and intent.qty > held_qty:
        return {"R0": "fail"}, "sell_exceeds_position"
    held = sum(p["qty"] * _last(p) * 100 for p in positions["positions"]
               if (p["market"], p["code"]) == (intent.market, intent.code))
    gross = sum(p["qty"] * _last(p) * 100 for p in positions["positions"])
    held0, gross0 = held, gross
    if intent.side == "buy":
        held += amount
        gross += amount
    else:
        held -= min(amount, held)
        gross -= min(amount, gross)
    # 门禁 N29：held/gross 为浮点累加、amount 为 int——统一到整数分再比较
    held, gross = int(round(held)), int(round(gross))
    # 门禁26#20（medium）：超限持仓的「严格递减」卖出必须放行（风险递减操作契约，
    # 门禁#2/23#15 同源）——绝对上限只约束不递减的单；部分减仓 40%→35% 不再被拒。
    de_risk = (intent.side == "sell" and held <= held0 and gross <= gross0)
    checks["R1"] = "pass" if de_risk or held <= equity * risk_cfg["single_max_pct"] else "fail"
    checks["R2"] = "pass" if de_risk or gross <= equity * risk_cfg["gross_max_pct"] else "fail"
    # R3 当日委托笔数
    checks["R3"] = "pass" if day_orders < risk_cfg["max_orders_per_day"] else "fail"
    # R4 板别（门禁26#8：matching.SUPPORTED_BOARDS 单一来源，与 gate_two 同集合）
    from core.backtest.matching import SUPPORTED_BOARDS
    checks["R4"] = "pass" if meta_ok and board in SUPPORTED_BOARDS else "fail"
    # R5 lot（qty 已在 plan 侧整手取整；此处防御性复检）
    # 门禁23#15（medium，M15）：A股零股必须一次性卖出——卖出不受整手约束，否则
    # 非整手持仓永卖不掉，违背「降风险单必须放行」的门禁#2 契约。
    lot = intent.lot_size
    if getattr(intent, "side", "buy") == "sell":
        checks["R5"] = "pass" if intent.qty > 0 else "fail"
    else:
        checks["R5"] = "pass" if lot and intent.qty >= lot and intent.qty % lot == 0 else "fail"
    # R6 limit_price 带内（market 单恒 pass）；门禁 P20：limit 单缺价 = 非法，不得放行
    if intent.order_type == "limit":
        # 门禁23#3（low，L3）：band 非空≠二元组——1 元素 band 会让下标越界炸闸而非
        # fail-closed；未知 order_type 也按非法处理（else 此前把一切当 market 放行）。
        ok = (intent.limit_price is not None and len(intent.band or ()) >= 2
              and intent.band[0] <= intent.limit_price <= intent.band[1])
        checks["R6"] = "pass" if ok else "fail"
    elif intent.order_type == "market":
        checks["R6"] = "pass"
    else:
        checks["R6"] = "fail"
    # R7 交易日且未过期
    checks["R7"] = "pass" if is_trading_day and intent.exec_date <= intent.expire_date else "fail"
    # R8 授权上限不得宽于风控硬上限（仅 daily_grant 路径）
    if grant is not None:
        ok8 = (grant["single_max_cents"] <= equity * risk_cfg["single_max_pct"]
               and grant["gross_max_cents"] <= equity * risk_cfg["gross_max_pct"])
        checks["R8"] = "pass" if ok8 else "fail"
    else:
        checks["R8"] = "pass"

    order = ("R1", "R2", "R3", "R4", "R5", "R6", "R7", "R8")
    reasons = {"R1": "single_position_cap", "R2": "gross_position_cap", "R3": "order_rate_cap",
               "R4": "board_not_supported", "R5": "invalid_lot", "R6": "limit_price_out_of_band",
               "R7": None, "R8": "grant_wider_than_risk"}
    for k in order:
        if checks[k] == "fail":
            if k == "R7":
                return checks, ("expired" if intent.exec_date > intent.expire_date else "not_trading_day")
            return checks, reasons[k]
    return checks, None


# 闸二环境类原因：不计熔断连拒（§5.3 触发 2 定义）
GATE2_REJECT_REASONS = ("buy_limit_up_locked", "sell_limit_down_locked",
                        "participation_cap", "price_deviation")
# 门禁26#24（medium）：limit_rule_unavailable=规则缺口（环境/数据配置面），与
# exec_data_unavailable 同族——必须计入环境集：risk2_streak 对它 continue 不打断链、
# maybe_break 不为它拉击连计数。
GATE2_ENV_REASONS = ("exec_data_unavailable", "limit_rule_unavailable")


def gate_two(intent, risk_cfg, exec_bar, board, is_st, limit_rules, grant_active):
    """执行时点闸二（§4.6）。exec_bar: {open, amount_cents, prev_close} 或 None。

    返回 (checks, reject|None)；reject=exec_data_unavailable 属环境类，不计熔断。
    """
    checks = {}
    if not grant_active:
        return {"R13": "fail"}, "circuit_breaker_halted"
    checks["R13"] = "pass"
    from core.backtest.matching import REJECT_BOARD, SUPPORTED_BOARDS
    if not board or board not in SUPPORTED_BOARDS:
        # 门禁 N35：meta 缺失 board 不得让 resolve_limit_pct 抛异常逃出（R4 同因拒绝）。
        # 门禁23#14（medium，M14）：规则文件覆盖 star/bse 时 gate_two 也必须按 R4 支持集
        # （matching.SUPPORTED_BOARDS 单一来源）拒绝——闸一 R4 禁的板别不得从闸二漏网。
        return {"R13": "pass", "R4": "fail"}, REJECT_BOARD
    if exec_bar is None or exec_bar.get("open") is None or exec_bar.get("amount_cents") is None \
            or exec_bar.get("prev_close") is None:
        # fail-closed（A-23）：Feed DEGRADED 且无当日日线 → 拒绝，不退回旧数据
        return {"R13": "pass", "R9": "skip", "R10": "skip", "R11": "skip", "R12": "skip"}, \
            "exec_data_unavailable"
    try:
        pct = resolve_limit_pct(limit_rules, board, is_st, intent.exec_date)
    except DataError:
        # 门禁23#12（medium，M12）：无匹配规则（规则过期/缺通配项）是数据面缺口的
        # fail-closed 拒绝，不得让异常逃穿 (checks, reject) 契约、中断整批执行。
        return {"R13": "pass", "R9": "skip", "R10": "skip", "R11": "skip", "R12": "skip"},             "limit_rule_unavailable"
    # 门禁 P42：涨跌停价一律走 matching.limit_prices（Decimal HALF_UP，M1 单一真相源）——
    # 内建 round() 银行家舍入会在边界一分处让闸二与回测结论相反（违悲观侧原则）
    from core.backtest.matching import limit_prices
    up, down = limit_prices(exec_bar["prev_close"], pct)
    o = float(exec_bar["open"])
    if intent.side == "buy":
        checks["R9"] = "pass" if o < up else "fail"       # 一字/封死涨停不可买（开盘价口径，V12 悲观侧）
        checks["R10"] = "skip"
        if checks["R9"] == "fail":
            return checks, "buy_limit_up_locked"
    else:
        checks["R9"] = "skip"
        checks["R10"] = "pass" if o > down else "fail"
        if checks["R10"] == "fail":
            return checks, "sell_limit_down_locked"
    amount = int(round(intent.qty * o * 100))
    checks["R11"] = "pass" if amount <= exec_bar["amount_cents"] * risk_cfg["participation_max"] else "fail"
    if checks["R11"] == "fail":
        return checks, "participation_cap"
    ref = float(intent.ref_close)
    dev = abs(o - ref) / ref if ref else float("inf")
    checks["R12"] = "pass" if dev <= risk_cfg["max_price_deviation_pct"] else "fail"
    if checks["R12"] == "fail":
        return checks, "price_deviation"
    return checks, None
