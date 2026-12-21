"""只读市场数据接口 + 运行上下文（详设 v3.2.2 §3.3 / 协议 v2.5 §4）。"""

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from .errors import DataError, EnvError, _wrap_sqlite
from .signal import is_valid_date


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
    as_of: str          # v3.2：该行属性的实际时点 = data_as_of（快照时点，非查询时点）
    pit: str            # v3.2：'derived' | 'snapshot'


ATTR_SCHEMA_VERSION = "2"   # v3.2：SymbolAttr 增 as_of/pit → 结构版本 "1"→"2"（进 rules_hash）

# daily_kline 可用列（cross_section 字段白名单）
_DAILY_COLS = ("market", "code", "date", "open", "high", "low", "close", "volume", "amount_cents")
# 首版仅日线（market.db 只产 daily_kline；模块 min_freq 钉死 1d）
_SUPPORTED_FREQS = {"1d"}


def system_now() -> str:
    """唯一时钟入口（G2/C-v3.2-9）。返回 UTC ISO8601 字符串。

    全仓只有本函数允许调用 datetime.now()；其余时钟一律来自 Ctx.clock（调度器注入）。
    """
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


class MarketReader(Protocol):
    """模块唯一数据入口，只读。"""

    data_as_of: str            # MAX(daily_kline.date)，全仓唯一来源（C-v3.2-6）
    def bars(self, market, code, start, end, freq="1d", as_of=None) -> list[Bar]: ...
    def cross_section(self, date, fields, freq="1d", as_of=None) -> list[dict]: ...
    def trading_days(self, start, end, as_of=None) -> list[str]: ...
    def daily_dates(self, start, end, as_of=None) -> list[str]: ...
    def meta(self, market, code) -> Meta | None: ...
    def universe_attributes(self, as_of=None) -> list[SymbolAttr]: ...


class SqliteMarketReader:
    """标准库 sqlite3 只读实现：mode=ro + PRAGMA query_only=ON，无写方法。"""

    def __init__(self, db_path: str):
        # 用 as_uri() 正确转义路径中的 ?/# 等特殊字符，避免 file:...?mode=ro 被误解析
        uri = Path(db_path).resolve().as_uri() + "?mode=ro"
        try:
            self._conn = sqlite3.connect(uri, uri=True)
        except sqlite3.Error as e:
            raise EnvError(f"market.db 缺失或不可打开: {db_path}: {e}") from e
        try:
            self._conn.execute("PRAGMA query_only=ON")
            self._conn.row_factory = sqlite3.Row
        except Exception:
            self._conn.close()
            raise
        self._data_as_of = None   # 懒加载：首次访问 data_as_of 时算一次并缓存
        self._date_index = None   # 懒加载：daily_kline 是否有以 date 起头的索引（C8 选路）

    @property
    def conn(self):
        return self._conn

    def query_only(self) -> bool:
        return bool(self._conn.execute("PRAGMA query_only").fetchone()[0])

    def close(self):
        self._conn.close()

    @_wrap_sqlite
    def _load_data_as_of(self) -> str:
        val = self._conn.execute("SELECT MAX(date) FROM daily_kline").fetchone()[0]
        if val is None:
            raise EnvError("data_as_of_unavailable: daily_kline 无数据")
        return val

    @property
    def data_as_of(self) -> str:
        """MAX(daily_kline.date)，全仓唯一来源；首次访问算一次并缓存。"""
        if self._data_as_of is None:
            self._data_as_of = self._load_data_as_of()
        return self._data_as_of

    def _check_freq(self, freq: str) -> None:
        if freq not in _SUPPORTED_FREQS:
            raise DataError(
                f"不支持的频率 {freq!r}（仅支持 {sorted(_SUPPORTED_FREQS)}，market.db 只有 daily_kline）"
            )

    def _cap(self, as_of) -> str:
        """as_of=None 一律按 data_as_of 封顶（C-v3.2-6），不存在「不截断」分支。"""
        return as_of if as_of is not None else self.data_as_of

    @_wrap_sqlite
    def bars(self, market, code, start, end, freq="1d", as_of=None) -> list[Bar]:
        self._check_freq(freq)
        cap = self._cap(as_of)
        sql = (
            "SELECT market, code, date, open, high, low, close, volume, amount_cents "
            "FROM daily_kline WHERE market=? AND code=? AND date>=? AND date<=? AND date<=? "
            "ORDER BY date"
        )
        rows = self._conn.execute(sql, (market, code, start, end, cap)).fetchall()
        return [
            Bar(market=r["market"], code=r["code"], date=r["date"], open=r["open"],
                high=r["high"], low=r["low"], close=r["close"], volume=r["volume"],
                amount_cents=r["amount_cents"])
            for r in rows
        ]

    @_wrap_sqlite
    def cross_section(self, date, fields, freq="1d", as_of=None) -> list[dict]:
        self._check_freq(freq)
        unknown = [f for f in fields if f not in _DAILY_COLS]
        if unknown:
            raise DataError(
                f"cross_section 不支持的字段: {unknown}（可用 {list(_DAILY_COLS)}）"
            )
        cols = [f for f in _DAILY_COLS if f in fields]
        if not cols:
            cols = ["market", "code", "date"]
        cap = self._cap(as_of)
        sql = f"SELECT {', '.join(cols)} FROM daily_kline WHERE date=? AND date<=?"
        return [dict(r) for r in self._conn.execute(sql, (date, cap)).fetchall()]

    @_wrap_sqlite
    def trading_days(self, start, end, as_of=None) -> list[str]:
        cap = self._cap(as_of)
        sql = "SELECT date FROM trade_calendar WHERE date>=? AND date<=? AND date<=? ORDER BY date"
        return [r["date"] for r in self._conn.execute(sql, (start, end, cap)).fetchall()]

    @_wrap_sqlite
    def daily_dates(self, start, end, as_of=None) -> list[str]:
        """daily_kline 实际出现过的日期（降级日历，协议 v2.8 §4 F1-4 / §7.3）。

        trade_calendar 空时，run.py 用它作降级日历；只返回 ≤ as_of 的日期。

        C8 性能：`SELECT DISTINCT date ... ORDER BY date` 要扫区间内全部 (code,date) 行
        （实测 18 年段 ~2.8s、全史 ~16s），而回退日历每次都要它。改成沿 idx_kline_date
        跳扫的递归 CTE：每个交易日一次 MIN(date) 索引定位，O(交易日数 × log N)，
        全史 8842 天实测 ~0.5s、2008 段 ~0.01s；结果与 DISTINCT 逐项相同（同 test 断言）。
        """
        cap = self._cap(as_of)
        up = end if cap >= end else cap
        if start > up:
            return []
        if self._has_date_index():
            sql = (
                "WITH RECURSIVE d(x) AS ("
                " SELECT (SELECT MIN(date) FROM daily_kline WHERE date>=? AND date<=?)"
                " UNION ALL"
                " SELECT (SELECT MIN(date) FROM daily_kline WHERE date > d.x AND date<=?)"
                " FROM d WHERE d.x IS NOT NULL"
                ") SELECT x FROM d WHERE x IS NOT NULL ORDER BY x"
            )
            return [r["x"] for r in self._conn.execute(sql, (start, up, up)).fetchall()]
        # 无 date 索引时递归 CTE 会逐日全表扫（更慢）：回落 DISTINCT（数据层 0001_init 契约有索引，此路仅兜底）
        sql = "SELECT DISTINCT date FROM daily_kline WHERE date>=? AND date<=? AND date<=? ORDER BY date"
        return [r["date"] for r in self._conn.execute(sql, (start, up, up)).fetchall()]

    def _has_date_index(self) -> bool:
        """daily_kline 上是否存在以 date 为前导列的索引（数据层 0001_init 的 idx_kline_date）。"""
        if self._date_index is None:
            found = False
            try:
                for idx in self._conn.execute("PRAGMA index_list(daily_kline)").fetchall():
                    name = idx[1]
                    cols = [r[2] for r in self._conn.execute(
                        f"PRAGMA index_info({json.dumps(name)})").fetchall()]
                    if cols and cols[0] == "date":
                        found = True
                        break
            except sqlite3.DatabaseError:
                found = False
            self._date_index = found
        return self._date_index

    @_wrap_sqlite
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

    @_wrap_sqlite
    def universe_attributes(self, as_of=None) -> list[SymbolAttr]:
        # §3.3 C-v3.2-4：as_of 只做合法性校验（格式错→DataError；未来→EnvError as_of_in_future），
        # 不做行过滤；每行回填 as_of=data_as_of 与 pit。reader 不做 PIT 判定（判定在 selector）。
        data_as_of = self.data_as_of
        if as_of is not None:
            if not is_valid_date(as_of):
                raise DataError(f"as_of 必须为合法 YYYY-MM-DD 日期，got {as_of!r}")
            if as_of > data_as_of:
                raise EnvError(f"as_of_in_future: as_of={as_of!r} > data_as_of={data_as_of!r}")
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
                       kind=r["kind"], first_seen=r["first_seen"], last_seen=r["last_seen"],
                       as_of=data_as_of, pit=_row_pit())
            for r in rows
        ]


def _row_pit() -> str:
    """行级 pit 标注（§3.3 pit 赋值表）。

    board/list_date/kind → derived；is_st/status/first_seen/last_seen → snapshot。
    行内恒含 snapshot 属性（is_st/status 等无时点列），故行级保守标 'snapshot'；
    'derived' 保留给数据层提供属性时点表（§13）后的未来语义。逐属性可用性以 §4.3 PIT 表为准。
    """
    return "snapshot"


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
