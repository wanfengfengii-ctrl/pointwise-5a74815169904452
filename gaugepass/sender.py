"""发送方：单遍流式、迟包重传、静默 MTU 自适应。

设计要点
--------
* 单遍消费 ``chunks``（每片 ≤4 KiB），外部片流不缓冲整个源件；
  已从片流取出但尚未被确认的字节保存在有界待发队列 ``pending`` 中
  （stop-and-wait 下队列长度只随“在途帧 + 收缩窗口”变化，为常数级）。
* 任意时刻至多一个在途帧。每轮交给 ``link.push``；回执给出连续确认
  前沿 ``ack``。迟包重放、回执丢弃等只表现为暂时没有新确认，发送方
  靠重传收敛，不丢字节。
* 连续 ``SILENT_LIMIT`` 轮无进展即视为档位失配，按更小载荷重组在途帧；
  观测到链路 MTU 下调时立即跟随。
* FIN 与覆盖源件末字节的帧同帧发出（线格式要求 FIN 必须带载荷）；
  若该帧的数据确认先于 FIN 回执到达，则用保存的末段重发 FIN。
  REJ 回执返回 False，FIN 验收回执返回 True。

状态量
------
* ``pending``：已取出但未确认的连续字节（逻辑起点为 ``ack``）
* ``frame_start``：在途帧首字节绝对偏移；在途帧为 ``pending`` 的一个前缀
* ``pulled``：已从片流取出的字节总数（片流耗尽后即源件总长）
* ``ack``：接收台连续确认前沿
"""

from __future__ import annotations

from typing import Iterable, Iterator

from . import wire
from .errors import WireError

#: 连续多少轮无进展则收缩载荷
SILENT_LIMIT = 3
#: 单帧最大重发次数（链路彻底失活时的兜底，正常场景远不会触顶）
MAX_FRAME_ATTEMPTS = 8192


class _ChunkStream:
    """把 ≤4KiB 的外部片流变成内部按需字节迭代器，仅保留小块残片。"""

    def __init__(self, chunks: Iterable[bytes]) -> None:
        self._iter: Iterator[bytes] = iter(chunks)
        self._leftover: bytes = b""
        self.exhausted = False

    def take(self, n: int) -> bytes:
        parts = [self._leftover]
        have = len(self._leftover)
        self._leftover = b""
        while have < n and not self.exhausted:
            try:
                chunk = next(self._iter)
            except StopIteration:
                self.exhausted = True
                break
            if not isinstance(chunk, (bytes, bytearray, memoryview)):
                raise WireError("chunks 只接受字节片")
            chunk = bytes(chunk)
            if not chunk:
                continue
            if len(chunk) > 4096:
                raise WireError("单遍接收的字节片不得超过 4 KiB")
            need = n - have
            if len(chunk) <= need:
                parts.append(chunk)
                have += len(chunk)
            else:
                parts.append(chunk[:need])
                self._leftover = chunk[need:]
                have = n
                break
        return b"".join(parts)


def _check_job(job: int) -> int:
    if not isinstance(job, int) or isinstance(job, bool):
        raise WireError("job 必须为整数")
    if not 1 <= job <= wire.MAX_JOB:
        raise WireError("job 必须是唯一正 u32")
    return job


def send(link, job: int, chunks: Iterable[bytes]) -> bool:
    """把构成一个 GP01 源件的字节片流可靠送抵接收台。

    成功（同次 send 内验收通过）返回 True；源件被接收台拒绝返回 False。
    """
    _check_job(job)
    stream = _ChunkStream(chunks)

    mtu = getattr(link, "mtu", wire.MTU_MAX)
    cap = mtu - wire.PACKET_HEADER
    if cap <= 0:  # pragma: no cover - 防御
        raise WireError("链 MTU 不足以承载包头")

    pending = stream.take(cap)
    if not pending:
        raise WireError("空源件不允许发送")
    pulled = len(pending)
    ack = 0
    # 末段缓存：一旦在途帧覆盖源件末尾即记录，供 FIN 重发使用
    tail_start = -1
    tail = b""
    silent_rounds = 0
    attempts = 0

    while pending:
        frame_start = ack
        frame = pending[:cap]
        frame_end = frame_start + len(frame)
        is_fin = stream.exhausted and frame_end == pulled
        if is_fin:
            tail_start = frame_start
            tail = frame
        total = pulled if is_fin else 0

        packet = wire.encode_packet(
            job, frame_start, frame, fin=is_fin, total=total
        )
        receipts = link.push(packet)
        attempts += 1
        if attempts > MAX_FRAME_ATTEMPTS:
            raise WireError("重发次数触顶，链路无法收敛")

        progressed = False
        for raw in receipts:
            try:
                rcpt = wire.decode_receipt(raw)
            except WireError:
                continue
            if rcpt.job != job:
                continue
            if rcpt.rejected:
                return False
            if rcpt.fin:
                return rcpt.ack >= pulled
            if rcpt.ack > ack:
                ack = rcpt.ack
                progressed = True

        if progressed:
            silent_rounds = 0
        else:
            silent_rounds += 1

        # 从待发队列移除已确认前缀（pending 逻辑起点始终等于 ack）
        drop = ack - frame_start
        if drop > 0:
            pending = pending[drop:] if drop < len(pending) else b""

        # 跟随链路可见的 MTU 下调；静默若干轮则主动收缩
        link_mtu = getattr(link, "mtu", mtu)
        if link_mtu < mtu:
            mtu = link_mtu
            cap = mtu - wire.PACKET_HEADER
            silent_rounds = 0
        elif silent_rounds >= SILENT_LIMIT:
            new_mtu = max(wire.MTU_MIN, mtu // 2)
            if new_mtu >= mtu:
                new_mtu = wire.MTU_MIN
            mtu = new_mtu
            cap = mtu - wire.PACKET_HEADER
            silent_rounds = 0

        # 在途窗口还有未发完的待发字节时，不向片流续拉
        if len(pending) <= cap and not stream.exhausted:
            nxt = stream.take(cap - len(pending))
            if nxt:
                pending += nxt
                pulled += len(nxt)

        # 片流耗尽、待发字节全部确认，但 FIN 回执尚未到达：
        # 用保存的末段重组一个 FIN 帧继续重发
        if not pending and stream.exhausted and tail:
            pending = tail
            # tail 的逻辑起点是 tail_start；恢复后下一帧 frame_start
            # 由 ack 决定，这里需要让待发起点与 tail_start 对齐
            if ack > tail_start:
                pending = tail[ack - tail_start:]

    # pending 正常只在收到 FIN 验收回执后才会清空，到达这里属兜底
    raise WireError("发送终止但未取得验收回执")  # pragma: no cover
