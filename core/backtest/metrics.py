"""回测指标（第4单设计 v2.2 §3.7）。只在 Python 一处计算，百分比 round(x, 4)，分币整数。"""
import math

from core.signal import canonical_json


def max_drawdown(equities):
    """equities: [(date, equity_cents)]。返回 (谷日, 峰日, 回撤比例)；无回撤为 None。"""
    peak_v, peak_d, best = equities[0][1], equities[0][0], None
    for d, e in equities:
        if e > peak_v:
            peak_v, peak_d = e, d
        dd = e / peak_v - 1
        if dd < 0 and (best is None or dd < best[2]):
            best = (d, peak_d, dd)
    return best


def close_pairs(trades):
    """已平仓交易：买入成交行与之后同一只票的卖出成交行按先后配对，返回 [(buy, sell)]。"""
    open_buys, out = {}, []
    for t in trades:
        if t.status != "filled":
            continue
        key = (t.market, t.code)
        if t.side == "buy":
            open_buys.setdefault(key, []).append(t)
        elif open_buys.get(key):
            out.append((open_buys[key].pop(0), t))
    return out


def fee_sum(*rows):
    return sum((r.commission_cents or 0) + (r.stamp_tax_cents or 0)
               + (r.transfer_fee_cents or 0) + (r.slippage_cents or 0) for r in rows)


def _mean(xs):
    return sum(xs) / len(xs) if xs else None


def _year_stats(series, base_equity, closed):
    """series: 某年的 [(date, equity)]；base_equity: 上一年末净值（首年为本金）。"""
    peak, worst = base_equity, 0.0
    for _, e in series:
        peak = max(peak, e)
        worst = min(worst, e / peak - 1)
    n = len(closed)
    return {
        "total_return_pct": round(series[-1][1] / base_equity * 100 - 100, 4),
        "max_drawdown_pct": round(worst * 100, 4),
        "n_closed": n,
        "win_rate": round(sum(1 for p in closed if p > 0) / n, 4) if n else None,
    }


def compute_metrics(days, trades, capital_initial_cents, cost_complete):
    """返回 bt_metric 各列（不含 bt_id）的 dict。days 为 bt_day 行，trades 为 bt_trade 行。"""
    equities = [(r.date, r.equity_cents) for r in days]
    n_days = len(days)
    final = equities[-1][1]
    filled = [t for t in trades if t.status == "filled"]
    date_index = {d: i for i, (d, _) in enumerate(equities)}

    rets = [equities[i][1] / equities[i - 1][1] - 1 for i in range(1, n_days)]
    mean_r, std_r = _mean(rets), None
    if len(rets) >= 2:
        std_r = math.sqrt(sum((x - mean_r) ** 2 for x in rets) / (len(rets) - 1))

    pairs = close_pairs(trades)
    pnl = []
    for b, s in pairs:
        net = s.amount_cents - b.amount_cents - fee_sum(b, s)
        pnl.append((net, date_index[s.exec_date] - date_index[b.exec_date], net / b.amount_cents, s.exec_date))
    wins = [p for p in pnl if p[0] > 0]
    losses = [p for p in pnl if p[0] < 0]
    sum_win, sum_loss = sum(p[0] for p in wins), sum(p[0] for p in losses)

    by_year = {}
    for year in sorted({d[:4] for d, _ in equities}):
        series = [(d, e) for d, e in equities if d[:4] == year]
        base = next((e for d, e in reversed(equities) if d < series[0][0]), capital_initial_cents)
        by_year[year] = _year_stats(series, base, [p[0] for p in pnl if p[3][:4] == year])

    dd = max_drawdown(equities)
    return {
        "n_days": n_days,
        "n_orders": sum(r.n_orders for r in days),
        "n_fills": sum(r.n_fills for r in days),
        "n_rejected": sum(r.n_rejected for r in days),
        "n_closed": len(pnl),
        "total_return_pct": round(final / capital_initial_cents * 100 - 100, 4),
        "annualized_return_pct": round(((final / capital_initial_cents) ** (252 / n_days) - 1) * 100, 4),
        "max_drawdown_pct": round(dd[2] * 100, 4) if dd else None,
        "max_dd_peak": dd[1] if dd else None,
        "max_dd_end": dd[0] if dd else None,
        # 门禁26#12（low，L12）：值是按日收益×√252 的年化 Sharpe，列名必须自证口径
        "sharpe_annualized": round(mean_r / std_r * math.sqrt(252), 4) if std_r else None,
        "win_rate": round(len(wins) / len(pnl), 4) if pnl else None,
        # 门禁 N36：列名 *_pct 统一百分数口径（其余 *_pct 均已 ×100）
        "avg_win_pct": round(_mean([p[2] for p in wins]) * 100, 4) if wins else None,
        "avg_loss_pct": round(_mean([p[2] for p in losses]) * 100, 4) if losses else None,
        "profit_factor": round(sum_win / abs(sum_loss), 4) if sum_loss else None,
        "avg_hold_days": round(_mean([p[1] for p in pnl]), 4) if pnl else None,
        "turnover_total": round(sum(t.amount_cents for t in filled) / capital_initial_cents, 4),
        "total_fee_cents": fee_sum(*filled),
        "by_year_json": canonical_json(by_year),
        "relative_rank_only": int(not cost_complete),
    }
