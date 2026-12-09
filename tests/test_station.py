"""接收台 Station 测试。"""

import os
import random
import tempfile
import unittest

from gaugepass import gp01, wire
from gaugepass.station import Station


def _chunks(data, n=4096):
    for i in range(0, len(data), n):
        yield data[i : i + n]


class StationTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.st = Station(self.dir)

    def _feed_source(self, source, job=1, cap=wire.MAX_PAYLOAD):
        offset = 0
        frontier = 0
        total = len(source)
        while offset < total:
            piece = source[offset : offset + cap]
            fin = offset + len(piece) == total
            pkt = wire.encode_packet(
                job, offset, piece, fin=fin, total=total if fin else 0
            )
            rcpt = wire.decode_receipt(self.st.feed(pkt))
            self.assertEqual(rcpt.job, job)
            if fin:
                self.assertTrue(rcpt.fin)
                return rcpt
            self.assertFalse(rcpt.fin)
            frontier = rcpt.ack
            offset += len(piece)
        self.assertEqual(frontier, total)

    def test_clean_accept_latest_and_read(self):
        raw = random.Random(5).randbytes(3000)
        src = gp01.build_source(raw)
        rcpt = self._feed_source(src, job=23)
        self.assertFalse(rcpt.rejected)
        self.assertEqual(rcpt.ack, len(src))
        job, raw_size, value_range = self.st.latest()
        self.assertEqual((job, raw_size), (23, 3000))
        self.assertEqual(value_range, gp01.payload_range(raw))
        # read 边界
        self.assertEqual(self.st.read(0, 1), raw[:1])
        self.assertEqual(self.st.read(2999, 1), raw[2999:3000])
        whole = b"".join(
            self.st.read(i, min(4096, 3000 - i)) for i in range(0, 3000, 4096)
        )
        self.assertEqual(whole, raw)
        # 落盘文件
        self.assertTrue(os.path.isfile(os.path.join(self.dir, "job_23.gp01")))
        # 验收后 spool 已被原子替换，无残留待验件
        self.assertFalse(os.path.exists(os.path.join(self.dir, "spool.bin")))

    def test_read_errors(self):
        with self.assertRaises(ValueError):
            self.st.read(0, 1)  # 无件
        raw = b"\x00\x80\xff\x7f"
        self._feed_source(gp01.build_source(raw), job=3)
        with self.assertRaises(ValueError):
            self.st.read(0, 4097)
        with self.assertRaises(ValueError):
            self.st.read(0, 0)
        with self.assertRaises(ValueError):
            self.st.read(-1, 1)
        with self.assertRaises(ValueError):
            self.st.read(2, 4)  # 越界

    def test_garbage_and_bad_wire_packets_never_accept(self):
        self.assertIsNone(self.st.feed(b""))
        self.assertIsNone(self.st.feed(b"GARBAGE" * 10))
        self.assertIsNone(self.st.feed(wire.encode_packet(1, 0, b"x")[:10]))
        self.assertIsNone(self.st.latest())
        # 坏包之后好件仍可正常验收
        raw = random.Random(6).randbytes(256)
        self._feed_source(gp01.build_source(raw), job=4)
        self.assertEqual(self.st.latest()[0], 4)

    def test_reject_bad_source_keeps_old(self):
        raw_a = random.Random(7).randbytes(512)
        self._feed_source(gp01.build_source(raw_a), job=11)
        bad = bytearray(gp01.build_source(raw_a))
        bad[-1] ^= 0xFF
        rcpt = self._feed_source(bytes(bad), job=12)
        self.assertTrue(rcpt.rejected)
        # 旧件照读
        self.assertEqual(self.st.latest()[0], 11)
        self.assertEqual(self.st.read(0, 16), raw_a[:16])
        self.assertFalse(os.path.exists(os.path.join(self.dir, "spool.bin")))
        # 续收好件
        raw_b = random.Random(8).randbytes(777)
        self._feed_source(gp01.build_source(raw_b), job=13)
        self.assertEqual(self.st.latest()[0], 13)
        whole = b"".join(
            self.st.read(i, min(4096, 777 - i)) for i in range(0, 777, 4096)
        )
        self.assertEqual(whole, raw_b)
        # 旧 job 的迟包重放仍给原终态回执
        tail = gp01.build_source(raw_a)
        pkt = wire.encode_packet(
            11, len(tail) - 20, tail[-20:], fin=True, total=len(tail)
        )
        replay = wire.decode_receipt(self.st.feed(pkt))
        self.assertTrue(replay.fin)
        self.assertFalse(replay.rejected)
        self.assertEqual(replay.ack, len(tail))

    def test_out_of_order_and_duplicate(self):
        raw = random.Random(9).randbytes(5000)
        src = gp01.build_source(raw)
        job = 17
        cap = 1000
        pieces = []
        offset = 0
        while offset < len(src):
            piece = src[offset : offset + cap]
            pieces.append((offset, piece))
            offset += len(piece)
        total = len(src)
        # 乱序投喂（先 1 再 0 再重复 0，其余按序），重复片段天然幂等
        count = len(pieces)
        self.assertGreaterEqual(count, 4)
        order = [1, 0, 0] + list(range(2, count))
        for idx in order:
            off, piece = pieces[idx]
            fin = off + len(piece) == total
            self.st.feed(
                wire.encode_packet(
                    job, off, piece, fin=fin, total=total if fin else 0
                )
            )
        job_id, raw_size, _ = self.st.latest()
        self.assertEqual(job_id, job)
        self.assertEqual(raw_size, 5000)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
