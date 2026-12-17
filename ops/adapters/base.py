"""OrderAdapter 协议（第4单设计 v2.4 §4.7）。首版只实现 DryRunAdapter；
UiClickAdapter / 券商 API 只定契约不实现（Q7/V13）。"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Ack:
    ok: bool
    broker_order_id: str
    filled_qty: int
    avg_price: "float | None"          # 门禁 P7：未成交/试运行合法为 None
    raw: dict = field(default_factory=dict)
    ts: str = ""


@dataclass(frozen=True)
class OrderState:
    broker_order_id: str
    status: str          # accepted | filled | cancelled | unknown
    filled_qty: int = 0


@dataclass(frozen=True)
class CancelAck:
    ok: bool
    raw: dict = field(default_factory=dict)


class OrderAdapter:
    """Protocol（鸭子类型）。契约红线：
    - 不得修改意图、不得自行决定数量/价格；
    - place 内禁止任何重试（selfcheck S11 拦截）；
    - 异常由编排层（scripts/ops.py）捕获 → rejected(adapter_error) + abort_mismatch 审计。
    """

    name = ""

    def capabilities(self) -> dict:
        raise NotImplementedError

    def place(self, intent, clock):
        raise NotImplementedError

    def query(self, broker_order_id: str):
        raise NotImplementedError

    def cancel(self, broker_order_id: str):
        raise NotImplementedError
