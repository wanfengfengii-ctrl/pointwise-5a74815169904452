"""有损链路测试桩。

行为（可由构造参数关闭，默认开启题目要求的全部故障）：

* 链路上限初始 1200 字节，可在第 ``hold_at`` 个 push（默认第 110 包）
  静默降至 576 字节；超过当前 MTU 的包直接丢弃（不计入投递）。
* 降档前可扣下一个合规包（迟包）：降档后首个合规新包抵达时，把被扣
  包补投给接收台。
* 全链路可丢一回执（默认丢掉补投之后的第一张数据回执，FIN 回执不丢，
  保证验收终态可见）。
* push 次数上限 ``push_cap``（默认 320），超出抛 :class:`RuntimeError`。

``link.push(packet) -> list[bytes]`` 返回**本轮**新产生的回执列表。
"""

from __future__ import annotations

from typing import List, Optional

from . import wire
from .errors import WireError
from .station import Station


class Link:
    def __init__(
        self,
        station: Station,
        *,
        initial_mtu: int = wire.MTU_MAX,
        min_mtu: int = wire.MTU_MIN,
        hold_at: int = 110,
        push_cap: int = 320,
        downgrade: bool = True,
        hold_one: bool = True,
        drop_one_receipt: bool = True,
    ) -> None:
        self.station = station
        self.min_mtu = min_mtu
        self.hold_at = hold_at
        self.push_cap = push_cap
        self._downgrade = downgrade
        self._hold_one = hold_one
        self._drop_one_receipt = drop_one_receipt
        self.mtu = initial_mtu
        self.pushes = 0
        self.dropped_oversize = 0
        self.held_packet: Optional[bytes] = None
        self.held_delivered = False
        self.receipts_dropped = 0
        self._receipt_drop_consumed = False
        self._downgraded = False

    # ------------------------------------------------------------------
    def push(self, packet: bytes) -> List[bytes]:
        self.pushes += 1
        if self.pushes > self.push_cap:
            raise RuntimeError(
                "push 次数超过上限 %d（第 %d 次 push）"
                % (self.push_cap, self.pushes)
            )
        if not isinstance(packet, (bytes, bytearray, memoryview)):
            raise WireError("push 仅接受 bytes 包")
        packet = bytes(packet)

        # 降档时机：第 hold_at 个 push（无论该包合规与否，档位即变）
        if (
            self._downgrade
            and not self._downgraded
            and self.pushes >= self.hold_at
        ):
            self.mtu = self.min_mtu
            self._downgraded = True

        receipts: List[bytes] = []

        # 降档当刻：把这一个（降档前尺度下的）合规包扣下，作为迟包
        if (
            self._downgraded
            and self._hold_one
            and self.held_packet is None
            and not self.held_delivered
            and len(packet) <= wire.MTU_MAX
        ):
            self.held_packet = packet
            return receipts  # 本轮无回执：包被扣住

        # 超限即丢（扣包动作优先于超限判定，故被扣包不会在这里丢）
        if len(packet) > self.mtu:
            self.dropped_oversize += 1
            return receipts

        redelivered_this_round = False
        # 降档后首个合规新包：先补投被扣迟包
        if (
            self._downgraded
            and self._hold_one
            and self.held_packet is not None
        ):
            held = self.held_packet
            self.held_packet = None
            held_receipt = self.station.feed(held)
            self.held_delivered = True
            redelivered_this_round = True
            if held_receipt is not None:
                if self._should_drop(held_receipt, redelivered=True):
                    self.receipts_dropped += 1
                else:
                    receipts.append(held_receipt)

        receipt = self.station.feed(packet)
        if receipt is not None:
            if self._should_drop(receipt, redelivered=False):
                self.receipts_dropped += 1
            else:
                receipts.append(receipt)
        return receipts

    # ------------------------------------------------------------------
    def _should_drop(self, receipt: bytes, *, redelivered: bool) -> bool:
        if not self._drop_one_receipt or self._receipt_drop_consumed:
            return False
        try:
            parsed = wire.decode_receipt(receipt)
        except WireError:
            return False
        # FIN/REJ 回执不丢，保证终态可见；只丢一张普通数据回执，
        # 优先丢补投迟包产生的那张
        if parsed.fin:
            return False
        if redelivered:
            self._receipt_drop_consumed = True
            return True
        if self.held_delivered:
            # 迟包已补投且其回执未被丢，则在随后的数据回执上兑现一次丢弃
            self._receipt_drop_consumed = True
            return True
        return False

    # ------------------------------------------------------------------
    def stats(self) -> dict:
        return {
            "pushes": self.pushes,
            "mtu": self.mtu,
            "dropped_oversize": self.dropped_oversize,
            "held_delivered": self.held_delivered,
            "receipts_dropped": self.receipts_dropped,
        }
