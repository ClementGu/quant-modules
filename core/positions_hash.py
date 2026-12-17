"""持仓快照哈希（第4单设计 v2.2 §3.9 唯一定义）。

positions_hash = sha256(canonical_json(持仓快照逐行 {market, code, qty, buy_date, buy_price}，
                                      按 (market, code) 排序))

回测与操作层共用本函数：算法相同、快照来源不同（回测取意图产生日收盘后的内存持仓，
操作层取人工确认的持仓文件规范化后的同样结构）。
"""

import hashlib

from core.signal import canonical_json


def positions_hash(rows) -> str:
    """rows: 可迭代的 {market, code, qty, buy_date, buy_price} 映射；qty 为 int，buy_price 为 float。"""
    snap = sorted(
        (
            {"market": str(r["market"]), "code": str(r["code"]), "qty": int(r["qty"]),
             "buy_date": str(r["buy_date"]), "buy_price": float(r["buy_price"])}
            for r in rows
        ),
        key=lambda x: (x["market"], x["code"]),
    )
    return hashlib.sha256(canonical_json(snap).encode("utf-8")).hexdigest()
