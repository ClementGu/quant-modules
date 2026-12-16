"""sentiment 模块自测（07 v2.8 §10.3：固定 fixture 确定性）。"""

import os
import sqlite3
import sys
import tempfile
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from core import SqliteMarketReader
from core.context import Ctx
from core.module import load_module_yaml
from modules.sentiment.impl import Module

RULES = [
    {"board": "main", "is_st": False, "limit_pct": 0.10, "effective_from": "1990-12-19"},
    {"board": "main", "is_st": True, "limit_pct": 0.05, "effective_from": "1990-12-19", "effective_to": "2026-07-05"},
    {"board": "main", "is_st": True, "limit_pct": 0.10, "effective_from": "2026-07-06"},
    {"board": "gem", "is_st": None, "limit_pct": 0.20, "effective_from": "2020-08-24"},
    {"board": "star", "is_st": None, "limit_pct": 0.20, "effective_from": "2019-07-22"},
    {"board": "bse", "is_st": None, "limit_pct": 0.30, "effective_from": "2021-11-15"},
]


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
    days = _weekdays("2024-01-02", 26)
    for d in days:
        conn.execute("INSERT INTO trade_calendar VALUES (?)", (d,))
    for market, code, board in (("sh", "600000", "main"), ("sz", "000001", "main"), ("sz", "300001", "gem")):
        conn.execute("INSERT INTO meta_symbol VALUES (?,?,?,?,?,?)",
                     (market, code, code, board, 0, "2023-01-04"))
        conn.execute("INSERT INTO symbol_registry VALUES (?,?,?,?,?,?)",
                     (market, code, "listed", "stock", "2023-01-04", days[-1]))
        for i, d in enumerate(days):
            c = 10.0 + 0.01 * i
            conn.execute("INSERT INTO daily_kline VALUES (?,?,?,?,?,?,?,?,?)",
                         (market, code, d, c, c * 1.05, c * 0.99, c, 100.0, 100000))
    conn.commit()
    conn.close()
    return db


def _run_once(db, cfg):
    reader = SqliteMarketReader(db)
    try:
        ctx = Ctx(date=reader.data_as_of, as_of=None, freq="1d", clock="",
                  market=reader, universe=[("sh", "600000"), ("sz", "000001"), ("sz", "300001")],
                  params={"limit_pct_by_board": RULES}, logger=None, cache=None)
        return Module(cfg).run(ctx)
    finally:
        reader.close()


def test_sentiment():
    with tempfile.TemporaryDirectory() as tmp:
        db = _make_db(tmp)
        cfg = load_module_yaml(os.path.join(os.path.dirname(os.path.abspath(__file__)), "module.yaml"))
        r1 = _run_once(db, cfg)
        r2 = _run_once(db, cfg)
        assert r1 == r2, "sentiment 两次运行必须逐字节一致"
        assert r1.phase in ("cold", "normal", "ferment", "climax", "recede")
    print("ALL PASS")


if __name__ == "__main__":
    test_sentiment()
