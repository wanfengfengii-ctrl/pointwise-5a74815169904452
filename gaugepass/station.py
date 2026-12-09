"""接收台：目录化重组、GP01 验收与原样读回。

存储约定（全部位于台目录内）::

    spool.bin              唯一在验作业的重组 spool（待验原样仅一份）
    index.json             最近一次验收通过的作业摘要
    job_<jobid>.gp01       已验收的 GP01 源件

验收全程只在 spool 上 seek/write，不把完整源件放进堆；GP01 结构、
CRC32 与 i16 极差均以 ≤4 KiB 块流式计算。坏线包（解码失败）返回
None 且不写入任何字节，因而不可能促成验收。
"""

from __future__ import annotations

import json
import os
import struct
import zlib
from collections import deque
from typing import List, Optional, Tuple

from . import gp01, wire
from .errors import GP01Error, WireError

_SPOOL = "spool.bin"
_INDEX = "index.json"
_TERMINAL_CACHE = 16


class _Active:
    __slots__ = ("job", "intervals", "frontier", "total", "path", "fh", "size")

    def __init__(self, directory: str, job: int) -> None:
        self.job = job
        # 已覆盖的闭区间片段列表，按起点有序、互不相交
        self.intervals: List[Tuple[int, int]] = []
        self.frontier = 0
        self.total: Optional[int] = None
        self.path = os.path.join(directory, _SPOOL)
        self.fh = open(self.path, "w+b")
        self.size = 0

    def close(self) -> None:
        try:
            self.fh.close()
        except Exception:  # pragma: no cover - 防御
            pass


class Station:
    """目录化接收台。"""

    def __init__(self, directory: str) -> None:
        self.directory = os.path.abspath(directory)
        os.makedirs(self.directory, exist_ok=True)
        self._active: Optional[_Active] = None
        # 终态作业（已验收 / 已拒绝）的回执缓存，供迟包重放
        self._terminal: "deque[Tuple[int, bytes]]" = deque(
            maxlen=_TERMINAL_CACHE
        )

    def close(self) -> None:
        """释放在验 spool 的文件句柄（已验收件不受影响）。"""
        if self._active is not None:
            self._active.close()
            self._active = None

    def __enter__(self) -> "Station":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # ------------------------------------------------------------------
    # 公开 API
    # ------------------------------------------------------------------
    def feed(self, packet) -> Optional[bytes]:
        """投喂一个线包，返回回执字节；坏线包返回 None。"""
        try:
            pkt = wire.decode_packet(packet)
        except WireError:
            return None

        cached = self._terminal_lookup(pkt.job)
        if cached is not None:
            # 迟包：原作业已终态，重放原回执且不改动任何数据
            return cached

        if self._active is None:
            self._active = _Active(self.directory, pkt.job)
        elif self._active.job != pkt.job:
            # 同一时刻只允许一个在验作业（待验原样限一份）
            return None

        active = self._active
        end = pkt.offset + len(pkt.payload)
        if end > 0x100000000:  # pragma: no cover - 受 u32 约束不会发生
            return None

        active.fh.seek(pkt.offset)
        active.fh.write(pkt.payload)
        active.fh.flush()
        if end > active.size:
            active.size = end
        self._merge(active, pkt.offset, end)
        active.frontier = self._contiguous_frontier(active)

        if pkt.fin:
            active.total = pkt.total
            return self._finalize(active)

        return wire.encode_receipt(pkt.job, active.frontier)

    def latest(self):
        """返回 ``(job, 原样字节数, 极差)``；从未验收成功返回 None。"""
        path = os.path.join(self.directory, _INDEX)
        if not os.path.isfile(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as fh:
                info = json.load(fh)
            return (int(info["job"]), int(info["raw_size"]), int(info["range"]))
        except (OSError, ValueError, KeyError):
            return None

    def read(self, offset: int, n: int) -> bytes:
        """读最近验收件的原样片段；无件或范围非法抛 ValueError。"""
        if not isinstance(offset, int) or isinstance(offset, bool):
            raise ValueError("offset 必须为整数")
        if not isinstance(n, int) or isinstance(n, bool):
            raise ValueError("n 必须为整数")
        if n <= 0 or n > 4096:
            raise ValueError("n 必须在 1..4096 之间")
        if offset < 0:
            raise ValueError("offset 不能为负")
        latest = self.latest()
        if latest is None:
            raise ValueError("台内没有验收通过的源件")
        job, raw_size, _ = latest
        if offset + n > raw_size:
            raise ValueError(
                "读取范围越界：offset=%d n=%d，原样仅 %d 字节"
                % (offset, n, raw_size)
            )
        path = os.path.join(self.directory, "job_%d.gp01" % job)
        with open(path, "rb") as fh:
            fh.seek(gp01.GP01_HEADER + offset)
            data = fh.read(n)
        if len(data) != n:  # pragma: no cover - 由范围检查保证
            raise ValueError("读取短少")
        return data

    # ------------------------------------------------------------------
    # 内部实现
    # ------------------------------------------------------------------
    def _terminal_lookup(self, job: int) -> Optional[bytes]:
        for cached_job, receipt in self._terminal:
            if cached_job == job:
                return receipt
        return None

    @staticmethod
    def _merge(active: _Active, start: int, end: int) -> None:
        """合并覆盖区间；重复 / 重叠投递天然幂等。"""
        intervals = active.intervals
        lo, hi = 0, len(intervals)
        while lo < hi:
            mid = (lo + hi) // 2
            if intervals[mid][0] <= start:
                lo = mid + 1
            else:
                hi = mid
        pos = lo
        intervals.insert(pos, (start, end))
        # 向后吞并重叠 / 相邻片段
        while pos + 1 < len(intervals) and intervals[pos + 1][0] <= intervals[pos][1]:
            merged = (
                intervals[pos][0],
                max(intervals[pos][1], intervals[pos + 1][1]),
            )
            intervals[pos : pos + 2] = [merged]
        # 向前吞并
        while pos > 0 and intervals[pos - 1][1] >= intervals[pos][0]:
            merged = (
                intervals[pos - 1][0],
                max(intervals[pos - 1][1], intervals[pos][1]),
            )
            intervals[pos - 1 : pos + 1] = [merged]
            pos -= 1

    @staticmethod
    def _contiguous_frontier(active: _Active) -> int:
        frontier = 0
        for start, end in active.intervals:
            if start <= frontier:
                if end > frontier:
                    frontier = end
            else:
                break
        return frontier

    def _remember_terminal(self, job: int, receipt: bytes) -> bytes:
        # 去重后保留最近若干终态作业
        cached = self._terminal_lookup(job)
        if cached is not None:
            self._terminal = deque(
                ((j, r) for j, r in self._terminal if j != job),
                maxlen=_TERMINAL_CACHE,
            )
        self._terminal.append((job, receipt))
        return receipt

    def _finalize(self, active: _Active) -> bytes:
        job = active.job
        total = active.total
        try:
            if active.frontier != total or active.size != total:
                raise GP01Error(
                    "FIN 覆盖不完整：frontier=%d size=%d total=%d"
                    % (active.frontier, active.size, total)
                )
            raw_size, value_range = self._validate_spool(active)
        except GP01Error:
            receipt = wire.encode_receipt(
                job, active.frontier, fin=True, rejected=True
            )
            active.close()
            self._safe_unlink(active.path)
            self._active = None
            return self._remember_terminal(job, receipt)

        dest = os.path.join(self.directory, "job_%d.gp01" % job)
        active.fh.flush()
        os.fsync(active.fh.fileno())
        active.close()
        os.replace(active.path, dest)
        self._active = None
        self._write_index(
            {
                "job": job,
                "source_size": total,
                "raw_size": raw_size,
                "range": value_range,
            }
        )
        receipt = wire.encode_receipt(job, total, fin=True, rejected=False)
        return self._remember_terminal(job, receipt)

    def _validate_spool(
        self, active: _Active
    ) -> Tuple[int, int]:
        """流式校验 spool 上的完整 GP01，返回 (原样长度, 极差)。"""
        fh = active.fh
        fh.seek(0)
        header = fh.read(gp01.GP01_HEADER)
        if len(header) != gp01.GP01_HEADER or header[:4] != gp01.MAGIC:
            raise GP01Error("坏魔数")
        (declared,) = struct.unpack("<I", header[4:8])
        if declared < gp01.MIN_RAW or declared > gp01.MAX_RAW:
            raise GP01Error("声明原样长度越界: %d" % declared)
        expected = gp01.GP01_HEADER + declared + gp01.GP01_TRAILER
        if expected != active.total:
            raise GP01Error(
                "错长：FIN 声明 %d，按源件长度字段应为 %d"
                % (active.total, expected)
            )

        crc = zlib.crc32(header)
        lo, hi = 32767, -32768
        pairs = 0
        carry = b""
        remain = declared
        while remain:
            block = fh.read(min(4096, remain))
            if not block:
                raise GP01Error("截断：原样未写满")
            remain -= len(block)
            crc = zlib.crc32(block, crc)
            # 极差流式统计，跨块保留至多 1 个零头字节；用 iter_unpack
            # 逐对产出，避免一次性物化整块 i16 的 Python int 元组
            buf = carry + block
            usable = len(buf) - (len(buf) & 1)
            if usable:
                for (value,) in struct.iter_unpack("<h", buf[:usable]):
                    if value < lo:
                        lo = value
                    if value > hi:
                        hi = value
                pairs += usable // 2
            carry = buf[usable:]
        if pairs == 0:
            raise GP01Error("原样不含完整 i16 样本对")
        trailer = fh.read(gp01.GP01_TRAILER)
        if len(trailer) != gp01.GP01_TRAILER:
            raise GP01Error("截断：缺少 CRC 尾")
        if fh.read(1):
            raise GP01Error("尾随字节")
        (stored_crc,) = struct.unpack("<I", trailer)
        if stored_crc != (crc & 0xFFFFFFFF):
            raise GP01Error(
                "CRC 不匹配：存储 %08x，实算 %08x"
                % (stored_crc, crc & 0xFFFFFFFF)
            )
        value_range = hi - lo
        return declared, value_range

    def _write_index(self, info: dict) -> None:
        path = os.path.join(self.directory, _INDEX)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(info, fh, separators=(",", ":"))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)

    @staticmethod
    def _safe_unlink(path: str) -> None:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
