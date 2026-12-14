"""只读市场数据接口 + 运行上下文（详设 v3.1 §3.3 / 协议 v2.3 §4）。"""

import sqlite3
from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True)
class Bar:
    market: str
    code: str
    date: str
    open: float
    high: float
    low: float
    close: float
    volume: float
    amount_cents: int


@dataclass(frozen=True)
class Meta:
    market: str
    code: str
    name: str
    board: str
    is_st: int
    list_date: str | None


@dataclass(frozen=True)
class SymbolAttr:
    market: str
    code: str
    board: str
    is_st: int
    list_date: str | None
    status: str | None
    kind: str | None
    first_seen: str | None
    last_seen: str | None


ATTR_SCHEMA_VERSION = "1"   # universe_attributes 返回结构版本（进 rules_hash）


class MarketReader(Protocol):
    """模块唯一数据入口，只读。"""

    def bars(self, market, code, start, end, freq="1d", as_of=None) -> list[Bar]: ...
    def cross_section(self, date, fields, freq="1d", as_of=None) -> list[dict]: ...
    def trading_days(self, start, end, as_of=None) -> list[str]: ...
    def meta(self, market, code) -> Meta | None: ...
    def universe_attributes(self, as_of=None) -> list[SymbolAttr]: ...


class SqliteMarketReader:
    """标准库 sqlite3 只读实现：mode=ro + PRAGMA query_only=ON，无写方法。"""

    def __init__(self, db_path: str):
        self._conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        self._conn.execute("PRAGMA query_only=ON")
        self._conn.row_factory = sqlite3.Row

    @property
    def conn(self):
        return self._conn

    def query_only(self) -> bool:
        return bool(self._conn.execute("PRAGMA query_only").fetchone()[0])

    def close(self):
        self._conn.close()

    def bars(self, market, code, start, end, freq="1d", as_of=None) -> list[Bar]:
        sql = (
            "SELECT market, code, date, open, high, low, close, volume, amount_cents "
            "FROM daily_kline WHERE market=? AND code=? AND date>=? AND date<=?"
        )
        params = [market, code, start, end]
        if as_of is not None:
            sql += " AND date<=?"
            params.append(as_of)
        sql += " ORDER BY date"
        rows = self._conn.execute(sql, params).fetchall()
        return [
            Bar(market=r["market"], code=r["code"], date=r["date"], open=r["open"],
                high=r["high"], low=r["low"], close=r["close"], volume=r["volume"],
                amount_cents=r["amount_cents"])
            for r in rows
        ]

    def cross_section(self, date, fields, freq="1d", as_of=None) -> list[dict]:
        cols = [f for f in ("market", "code", "date", "open", "high", "low",
                            "close", "volume", "amount_cents") if f in fields]
        if not cols:
            cols = ["market", "code", "date"]
        sql = f"SELECT {', '.join(cols)} FROM daily_kline WHERE date=?"
        return [dict(r) for r in self._conn.execute(sql, (date,)).fetchall()]

    def trading_days(self, start, end, as_of=None) -> list[str]:
        sql = "SELECT date FROM trade_calendar WHERE date>=? AND date<=?"
        params = [start, end]
        if as_of is not None:
            sql += " AND date<=?"
            params.append(as_of)
        sql += " ORDER BY date"
        return [r["date"] for r in self._conn.execute(sql, params).fetchall()]

    def meta(self, market, code) -> Meta | None:
        row = self._conn.execute(
            "SELECT market, code, name, board, is_st, list_date "
            "FROM meta_symbol WHERE market=? AND code=?",
            (market, code),
        ).fetchone()
        if row is None:
            return None
        return Meta(market=row["market"], code=row["code"], name=row["name"],
                    board=row["board"], is_st=row["is_st"], list_date=row["list_date"])

    def universe_attributes(self, as_of=None) -> list[SymbolAttr]:
        sql = (
            "SELECT m.market, m.code, m.board, m.is_st, m.list_date, "
            "r.status, r.kind, r.first_seen, r.last_seen "
            "FROM meta_symbol m "
            "LEFT JOIN symbol_registry r ON m.market=r.market AND m.code=r.code"
        )
        rows = self._conn.execute(sql).fetchall()
        return [
            SymbolAttr(market=r["market"], code=r["code"], board=r["board"],
                       is_st=r["is_st"], list_date=r["list_date"], status=r["status"],
                       kind=r["kind"], first_seen=r["first_seen"], last_seen=r["last_seen"])
            for r in rows
        ]


@dataclass
class Ctx:
    date: str
    as_of: str | None
    freq: str
    clock: str                     # 调度器注入，禁 now()
    market: MarketReader
    universe: list[tuple[str, str]]  # 本 run 的筛选池（selector 产出）
    params: dict
    logger: object
    cache: object
    degraded_reasons: list[str] = field(default_factory=list)

    def mark_degraded(self, reason: str) -> None:
        """多值降级原因；落库前由调度器 sorted(set(...)) 去重排序序列化。"""
        self.degraded_reasons.append(reason)
