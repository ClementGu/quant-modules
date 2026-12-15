"""trend 模块自测（07 v2.8 §10.3：固定 fixture 确定性）。"""

import os
import sqlite3
import sys
import tempfile
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from core import SqliteMarketReader
from core.context import Ctx
from core.module import load_module_yaml
from modules.trend.impl import Module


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
    days = _weekdays("2024-01-02", 130)
    for d in days:
        conn.execute("INSERT INTO trade_calendar VALUES (?)", (d,))
    for market, code, board in (("sh", "600000", "main"), ("sz", "000001", "main")):
        conn.execute("INSERT INTO meta_symbol VALUES (?,?,?,?,?,?)",
                     (market, code, code, board, 0, "2023-01-04"))
        conn.execute("INSERT INTO symbol_registry VALUES (?,?,?,?,?,?)",
                     (market, code, "listed", "stock", "2023-01-04", days[-1]))
        for i, d in enumerate(days):
            if code == "600000":
                close = 10.0 * (1.0 + 0.002 * i)
            else:
                close = 10.0
            conn.execute(
                "INSERT INTO daily_kline VALUES (?,?,?,?,?,?,?,?,?)",
                (market, code, d, close, close, close, close, 100.0, 100000),
            )
    conn.commit()
    conn.close()
    return db


def _run_once(db, cfg):
    reader = SqliteMarketReader(db)
    try:
        ctx = Ctx(date=reader.data_as_of, as_of=None, freq="1d", clock="",
                  market=reader, universe=[("sh", "600000"), ("sz", "000001")],
                  params={}, logger=None, cache=None)
        return Module(cfg).run(ctx)
    finally:
        reader.close()


def test_trend():
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_db(tmp)
        cfg = load_module_yaml(os.path.join(os.path.dirname(os.path.abspath(__file__)), "module.yaml"))
        r1 = _run_once(db, cfg)
        r2 = _run_once(db, cfg)
        assert r1 == r2, "trend 两次运行必须逐字节一致"
        assert any(s.code == "600000" for s in r1), "上升票应产信号"
    print("ALL PASS")


if __name__ == "__main__":
    test_trend()
