"""模块实现模板（07 v2.8 §10.6）。生成时把 {{MODULE_ID}} 替换为实际模块 id。"""

from core.context import Ctx
from core.module import ModuleBase
from core.signal import Signal


class Module(ModuleBase):
    """{{MODULE_ID}} 模块实现骨架。只实现 run(ctx) -> list[Signal]，无第二入口。"""

    def run(self, ctx: Ctx) -> list[Signal]:
        # TODO: 按协议实现 {{MODULE_ID}} 的信号定义与打分公式
        return []
