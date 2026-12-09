"""公开线格式（小端，定长头，无外部依赖）。

数据包（data packet），固定 22 字节头 + 载荷::

    偏移  尺寸  字段
    0     2     魔数 b"GP"
    2     1     版本，当前 1
    3     1     标志位：bit0 = FIN（本包携带源件总长度），其余位必须为 0
    4     4     u32 作业号 job（唯一正整数，1..0xFFFFFFFF）
    8     4     u32 本包首字节在源件中的绝对偏移 offset
    12    4     u32 载荷字节数 length（1..1178）
    16    4     u32 FIN 时为源件总长度；非 FIN 必须为 0
    20    2     保留，必须为 0
    22..       源件载荷 length 字节

回执（receipt），固定 12 字节::

    偏移  尺寸  字段
    0     2     魔数 b"GK"
    2     1     版本，当前 1
    3     1     标志位：bit0 = FIN 回执，bit1 = REJ（拒绝），其余位为 0
    4     4     u32 作业号 job
    8     4     u32 已连续确认到的源件偏移 ack（FIN 验收时等于源件总长）

载荷完整性不设逐包校验：源件尾部 CRC32 提供端到端完整性，结构不合法的
线包由接收方静默丢弃（feed 返回 None）。
"""

from __future__ import annotations

import struct
from typing import NamedTuple, Optional

from .errors import WireError

PACKET_MAGIC = b"GP"
RECEIPT_MAGIC = b"GK"
WIRE_VERSION = 1
PACKET_HEADER = 22
RECEIPT_HEADER = 12

FLAG_FIN = 0x01
FLAG_REJ = 0x02
_FLAG_MASK = FLAG_FIN | FLAG_REJ

#: 链路上限与静默降档后的保证上限
MTU_MAX = 1200
MTU_MIN = 576
MAX_PAYLOAD = MTU_MAX - PACKET_HEADER  # 1178
MIN_MTU_PAYLOAD = MTU_MIN - PACKET_HEADER  # 554

MAX_JOB = 0xFFFFFFFF


class Packet(NamedTuple):
    fin: bool
    job: int
    offset: int
    payload: bytes
    total: int  # 非 FIN 为 0


class Receipt(NamedTuple):
    fin: bool
    rejected: bool
    job: int
    ack: int


def _check_u32(value: int, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise WireError("%s 必须为整数" % name)
    if not 0 <= value <= 0xFFFFFFFF:
        raise WireError("%s 超出 u32 范围: %r" % (name, value))
    return value


def encode_packet(
    job: int, offset: int, payload: bytes, fin: bool = False, total: int = 0
) -> bytes:
    """按公开格式编码一个数据包。"""
    _check_u32(job, "job")
    if job == 0:
        raise WireError("job 必须为正整数")
    _check_u32(offset, "offset")
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise WireError("载荷必须为字节序列")
    payload = bytes(payload)
    _check_u32(len(payload), "length")
    if not payload:
        raise WireError("空载荷包不合法")
    if len(payload) > MAX_PAYLOAD:
        raise WireError("单包载荷超过 %d 字节" % MAX_PAYLOAD)
    flags = FLAG_FIN if fin else 0
    total_field = _check_u32(total, "total")
    if fin:
        if total_field < offset + len(payload):
            raise WireError("FIN 总长度小于末包覆盖范围")
    elif total_field != 0:
        raise WireError("非 FIN 包不得携带总长度")
    head = struct.pack(
        "<2sBBIIIIH",
        PACKET_MAGIC,
        WIRE_VERSION,
        flags,
        job,
        offset,
        len(payload),
        total_field,
        0,
    )
    return head + payload


def decode_packet(data: bytes) -> Packet:
    """解码数据包；任何结构问题抛 :class:`WireError`。"""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise WireError("线包必须为字节序列")
    if len(data) < PACKET_HEADER:
        raise WireError("短于包头")
    view = memoryview(data)
    magic, version, flags, job, offset, length, total, reserved = struct.unpack(
        "<2sBBIIIIH", view[:PACKET_HEADER]
    )
    if magic != PACKET_MAGIC:
        raise WireError("坏包魔数: %r" % bytes(magic))
    if version != WIRE_VERSION:
        raise WireError("不支持的版本: %d" % version)
    if flags & ~_FLAG_MASK:
        raise WireError("保留标志位置位: 0x%02x" % flags)
    if job == 0:
        raise WireError("job 必须为正整数")
    if length == 0:
        raise WireError("空载荷包不合法")
    if reserved != 0:
        raise WireError("保留字段非零")
    if len(view) != PACKET_HEADER + length:
        raise WireError(
            "包长与载荷字段不符：实际载荷 %d，声明 %d"
            % (len(view) - PACKET_HEADER, length)
        )
    if length > MAX_PAYLOAD:
        raise WireError("载荷超过链路最大允许")
    fin = bool(flags & FLAG_FIN)
    if not fin and total != 0:
        raise WireError("非 FIN 包携带了总长度")
    if fin and total < offset + length:
        raise WireError("FIN 总长度小于末包覆盖范围")
    return Packet(
        fin=fin,
        job=job,
        offset=offset,
        payload=bytes(view[PACKET_HEADER:]),
        total=total,
    )


def encode_receipt(
    job: int, ack: int, fin: bool = False, rejected: bool = False
) -> bytes:
    """编码回执。"""
    _check_u32(job, "job")
    if job == 0:
        raise WireError("job 必须为正整数")
    _check_u32(ack, "ack")
    flags = (FLAG_FIN if fin else 0) | (FLAG_REJ if rejected else 0)
    return struct.pack(
        "<2sBBII", RECEIPT_MAGIC, WIRE_VERSION, flags, job, ack
    )


def decode_receipt(data: bytes) -> Optional[Receipt]:
    """解码回执；结构问题抛 :class:`WireError`。"""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise WireError("回执必须为字节序列")
    if len(data) != RECEIPT_HEADER:
        raise WireError("回执长度必须为 %d 字节" % RECEIPT_HEADER)
    magic, version, flags, job, ack = struct.unpack(
        "<2sBBII", memoryview(data)[:RECEIPT_HEADER]
    )
    if magic != RECEIPT_MAGIC:
        raise WireError("坏回执魔数: %r" % bytes(magic))
    if version != WIRE_VERSION:
        raise WireError("不支持的回执版本: %d" % version)
    if flags & ~_FLAG_MASK:
        raise WireError("回执保留标志位置位: 0x%02x" % flags)
    if job == 0:
        raise WireError("job 必须为正整数")
    return Receipt(
        fin=bool(flags & FLAG_FIN),
        rejected=bool(flags & FLAG_REJ),
        job=job,
        ack=ack,
    )
