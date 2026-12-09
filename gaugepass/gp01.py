"""GP01 源件格式。

公开文件格式（全部小端）::

    偏移 0..3   魔数 b"GP01"
    偏移 4..7   u32  原样长度 L
    偏移 8..8+L 原样字节（i16 样本序列，按字节承载，L 允许奇数，
                范围极差按完整 i16 对计算，末尾不足一对的字节不参与极差）
    末尾 4 字节 u32 CRC32 —— 校验其之前的全部字节（魔数+长度+原样）

约束：2 <= L <= 262144（256 KiB）。CRC 为标准 zlib CRC32，
与 ``zlib.crc32`` 输出一致。
"""

from __future__ import annotations

import struct
import zlib
from typing import BinaryIO, Iterable, Optional

from .errors import GP01Error

#: 魔数
MAGIC = b"GP01"
#: 原样最小 / 最大字节数
MIN_RAW = 2
MAX_RAW = 256 * 1024
#: 源件固定结构尺寸
GP01_HEADER = 8
GP01_TRAILER = 4
#: 源件总长上限
MAX_SOURCE_SIZE = GP01_HEADER + MAX_RAW + GP01_TRAILER


def _check_raw_length(length: int) -> None:
    if not isinstance(length, int) or isinstance(length, bool):
        raise GP01Error("原样长度必须为整数")
    if length < MIN_RAW or length > MAX_RAW:
        raise GP01Error(
            "原样长度超出允许范围: %r（%d..%d）" % (length, MIN_RAW, MAX_RAW)
        )


def build_source(raw: bytes) -> bytes:
    """由原样字节构造完整 GP01 源件（一次性，适合小件）。"""
    if not isinstance(raw, (bytes, bytearray, memoryview)):
        raise GP01Error("原样必须是字节序列")
    raw = bytes(raw)
    _check_raw_length(len(raw))
    head = MAGIC + struct.pack("<I", len(raw))
    crc = zlib.crc32(head + raw) & 0xFFFFFFFF
    return head + raw + struct.pack("<I", crc)


def write_source_stream(out: BinaryIO, chunks: Iterable[bytes]) -> int:
    """流式写 GP01 源件，返回源件总字节数。

    采用两遍策略，但两遍都只接触流式块、不持有完整原样：
      1. 第一遍把原样块写入临时 spool 并增量累计 CRC（CRC 覆盖
         ``魔数 + 真实长度字段 + 原样``），同时统计长度；
      2. 回填 8 字节头后把 spool 原样回拷到目标文件，追加 CRC。

    为避免临时文件，调用方可直接把目标文件自身当 spool：先在偏移 8
    处写原样，再回填头部、再追加 CRC，本函数即按此实现——全程只有
    一个打开的文件、堆中只保留小块缓冲。
    """
    length = 0
    out.seek(0)
    out.write(MAGIC)
    length_pos = out.tell()
    out.write(b"\x00\x00\x00\x00")  # 长度占位
    assert out.tell() == GP01_HEADER
    for chunk in chunks:
        if not isinstance(chunk, (bytes, bytearray, memoryview)):
            raise GP01Error("原样块必须是字节序列")
        chunk = bytes(chunk)
        if chunk:
            out.write(chunk)
            length += len(chunk)
    _check_raw_length(length)
    # 回填真实长度
    out.seek(length_pos)
    out.write(struct.pack("<I", length))
    # 重算 CRC（覆盖尾前字节）：顺序重读刚写的文件，小块缓冲。
    out.seek(0)
    crc = 0
    while True:
        block = out.read(4096)
        if not block:
            break
        crc = zlib.crc32(block, crc)
    out.seek(0, 2)
    out.write(struct.pack("<I", crc & 0xFFFFFFFF))
    out.flush()
    return GP01_HEADER + length + GP01_TRAILER


def validate_source(
    source: bytes,
) -> Optional[bytes]:
    """校验完整 GP01 源件字节串。

    成功返回原样字节；坏魔数、错长、截断、错 CRC 或存在尾随字节时
    抛出 :class:`GP01Error`。
    """
    if not isinstance(source, (bytes, bytearray, memoryview)):
        raise GP01Error("源件必须是字节序列")
    view = memoryview(source)
    total = len(view)
    if total < GP01_HEADER + MIN_RAW + GP01_TRAILER:
        raise GP01Error("源件截断：总长 %d 不足最小结构" % total)
    if bytes(view[:4]) != MAGIC:
        raise GP01Error("坏魔数: %r" % bytes(view[:4]))
    (declared,) = struct.unpack("<I", view[4:8])
    if declared < MIN_RAW or declared > MAX_RAW:
        raise GP01Error("声明原样长度越界: %d" % declared)
    expected_total = GP01_HEADER + declared + GP01_TRAILER
    if total < expected_total:
        raise GP01Error(
            "截断：实际 %d 字节，按声明长度需 %d 字节" % (total, expected_total)
        )
    if total > expected_total:
        raise GP01Error(
            "尾随字节：实际 %d 字节，应为 %d 字节" % (total, expected_total)
        )
    (stored_crc,) = struct.unpack(
        "<I", view[expected_total - GP01_TRAILER:expected_total]
    )
    actual_crc = zlib.crc32(view[: expected_total - GP01_TRAILER]) & 0xFFFFFFFF
    if stored_crc != actual_crc:
        raise GP01Error(
            "CRC 不匹配：存储 %08x，实算 %08x" % (stored_crc, actual_crc)
        )
    return bytes(view[GP01_HEADER : GP01_HEADER + declared])


def payload_range(raw: bytes) -> int:
    """按 i16 小端样本计算极差（max-min）。

    原样按字节承载；完整 i16 对参与统计，末尾不足一对的零头字节忽略。
    例如原样 ``00 80 ff 7f`` 对应样本 -32768 与 +32767，极差为 65535。
    """
    if not isinstance(raw, (bytes, bytearray, memoryview)):
        raise GP01Error("原样必须是字节序列")
    view = memoryview(raw)
    pairs = len(view) // 2
    if pairs == 0:
        return 0
    lo = 32767
    hi = -32768
    # iter_unpack 逐对产出，避免大 int 元组瞬时占用堆
    for (value,) in struct.iter_unpack("<h", view[: pairs * 2]):
        if value < lo:
            lo = value
        if value > hi:
            hi = value
    return hi - lo
