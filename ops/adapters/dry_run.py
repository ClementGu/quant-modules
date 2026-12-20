"""DryRunAdapter（第4单设计 v2.4 §4.7 表：本单唯一实现）。

零外部副作用：不触网、不起子进程、不写文件；每意图单次 place 并写
exec_audit(action='place')。S11 合规：place 路径无循环、无 retry、无异常吞。
"""

from core.signal import canonical_json
from ops.adapters.base import Ack, CancelAck, OrderState


class DryRunAdapter:
    name = "dry_run"

    def __init__(self, conn):
        self._conn = conn

    def capabilities(self) -> dict:
        return {"supports_limit": True, "supports_cancel": True, "async_ack": False}

    def place(self, intent, clock) -> Ack:
        now = clock()
        ack = Ack(ok=True, broker_order_id=f"dry-{intent['intent_id'][:12]}",
                  filled_qty=0, avg_price=None, raw={"dry_run": True}, ts=now)
        self._conn.execute(
            "INSERT INTO exec_audit (intent_id, adapter, action, before_hash, after_hash, "
            "detail_json, ts) VALUES (?,?,?,?,NULL,?,?)",
            (intent["intent_id"], self.name, "place", None,
             canonical_json({"ok": ack.ok, "broker_order_id": ack.broker_order_id,
                             "filled_qty": ack.filled_qty, "avg_price": None,
                             "raw": ack.raw}), now))
        return ack

    def query(self, broker_order_id: str) -> OrderState:
        return OrderState(broker_order_id=broker_order_id, status="accepted", filled_qty=0)

    def cancel(self, broker_order_id: str) -> CancelAck:
        return CancelAck(ok=True, raw={"dry_run": True})
