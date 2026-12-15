"""exit code 契约 + 异常层级 + sqlite 异常映射（详设 v3.2.2 §3.1 / §3.6 / §10）。"""

import functools
import sqlite3
from enum import IntEnum


class ExitCode(IntEnum):
    OK = 0    # 成功跑完（含 degraded 完成）
    DATA = 1  # 数据问题：校验不过 / DQ 前置不过 / 数据异常，非零即失败
    ENV = 2   # 环境不足：库缺 / 配置缺 / 锁超时 / 数据源空 / limit_rules.yaml 缺失


class QuantError(Exception):
    """框架异常基类。非 0 一律 fail-closed；DATA 与 ENV 不得混用。"""

    def __init__(self, msg, code):
        super().__init__(msg)
        self.msg = msg
        self.code = code


class DataError(QuantError):
    """数据问题（exit 1）。"""

    def __init__(self, msg):
        super().__init__(msg, ExitCode.DATA)


class EnvError(QuantError):
    """环境不足（exit 2），必须打印明文。"""

    def __init__(self, msg):
        super().__init__(msg, ExitCode.ENV)


def _wrap_sqlite(fn):
    """§3.6 查询/写入期 sqlite 异常统一映射（C-v3.2-7）。

    MarketReader 与 AnalyticsStore 的所有 public 方法统一包装，禁止裸抛 sqlite3.*。
    映射后 msg 原样保留底层 sqlite 报错文本，前缀 f"{reason}: {原始报错}"。
    分类原则：库/表根本不可用 = 环境不足(2)；数据本身违反约束 = 数据问题(1)；拿不准一律落 1。
    """

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except sqlite3.OperationalError as e:
            msg = str(e).lower()
            if "no such table" in msg or "no such column" in msg:
                raise EnvError(f"schema_missing: {e}") from e
            if "locked" in msg or "disk i/o error" in msg:
                raise EnvError(f"db_busy: {e}") from e
            raise DataError(f"db_error: {e}") from e
        except sqlite3.IntegrityError as e:
            raise DataError(f"integrity_violation: {e}") from e
        except sqlite3.DatabaseError as e:
            msg = str(e).lower()
            if "file is not a database" in msg or "malformed" in msg:
                raise EnvError(f"db_unreadable: {e}") from e
            raise DataError(f"db_error: {e}") from e
        except sqlite3.Error as e:
            raise DataError(f"db_error: {e}") from e

    return wrapper
