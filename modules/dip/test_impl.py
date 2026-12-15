"""dip 模块自测（07 v2.8 §10.3：固定 fixture 确定性）。"""

import os
import sqlite3
import sys
import tempfile
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from core import SqliteMarketReader
from core.context import Ctx
from core.module import load_module_yaml
from modules.dip.impl import Module


def _weekdays(start, n):
    d = date.fromisoformat(start)
    out = []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _make_db(tmp):
    db = os.path.join(tmp, "market.db")
    conn = sqlite3.connect(db)
    conn.executescript(
        "CREATE TABLE meta_symbol (market TEXT, code TEXT, name TEXT, board TEXT, is_st INTEGER, list_date TEXT);"
        "CREATE TABLE symbol_registry (market TEXT, code TEXT, status TEXT, kind TEXT, first_seen TEXT, last_seen TEXT);"
        "CREATE TABLE daily_kline (market TEXT, code TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount_cents INTEGER);"
        "CREATE TABLE trade_calendar (date TEXT);"
    )
    days = _weekdays("2024-01-02", 22)
    for d in days:
        conn.execute("INSERT INTO trade_calendar VALUES (?)", (d,))
    conn.execute("INSERT INTO meta_symbol VALUES ('sh','600000','x','main',0,'2023-01-04')")
    conn.execute("INSERT INTO symbol_registry VALUES ('sh','600000','listed','stock','2023-01-04',?)", (days[-1],))
    # 22 根 bar：window=bars[-20:]（bars[2:22]）。bars[2..15] 从 10 涨到 11.5（+15%），
    # bars[16..21] 回撤到 ~11.04（drawdown≈4%），量从 100 缩到 50
    closes = []
    vols = []
    for i in range(22):
        if i < 2:
            closes.append(10.0)
            vols.append(100.0)
        elif i < 16:
            closes.append(10.0 + 1.6 * (i - 2) / 13.0)   # 10 -> 11.6（+16%，避开 0.15 浮点边界）
            vols.append(100.0)
        else:
            closes.append(11.6 - 0.46 * (i - 15) / 6.0)   # 回撤到 ~11.14
            vols.append(50.0)
    for i, d in enumerate(days):
        c = closes[i]
        conn.execute("INSERT INTO daily_kline VALUES (?,?,?,?,?,?,?,?,?)",
                     ("sh", "600000", d, c, c * 1.01, c * 0.99, c, vols[i], 100000))
    conn.commit()
    conn.close()
    return db


def _run_once(db, cfg):
    reader = SqliteMarketReader(db)
    try:
        ctx = Ctx(date=reader.data_as_of, as_of=None, freq="1d", clock="",
                  market=reader, universe=[("sh", "600000")],
                  params={}, logger=None, cache=None)
        return Module(cfg).run(ctx)
    finally:
        reader.close()


def test_dip():
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_db(tmp)
        cfg = load_module_yaml(os.path.join(os.path.dirname(os.path.abspath(__file__)), "module.yaml"))
        r1 = _run_once(db, cfg)
        r2 = _run_once(db, cfg)
        assert r1 == r2, "dip 两次运行必须逐字节一致"
        assert any(s.code == "600000" for s in r1), "回踩票应产信号"
    print("ALL PASS")


if __name__ == "__main__":
    test_dip()
