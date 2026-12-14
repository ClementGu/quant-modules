"""exit code 契约 + 异常层级（详设 v3.1 §3.1 / §10）。"""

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
