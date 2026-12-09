"""GP01 源件格式测试。"""

import os
import random
import struct
import tempfile
import unittest
import zlib

from gaugepass import gp01
from gaugepass.errors import GP01Error


class GP01BuildValidateTests(unittest.TestCase):
    def test_roundtrip_min_and_max(self):
        for size in (gp01.MIN_RAW, 1024, gp01.MAX_RAW):
            raw = bytes((i * 7) & 0xFF for i in range(size))
            src = gp01.build_source(raw)
            self.assertEqual(
                len(src), gp01.GP01_HEADER + size + gp01.GP01_TRAILER
            )
            self.assertEqual(gp01.validate_source(src), raw)

    def test_magic_and_layout(self):
        raw = b"\x01\x02\x03\x04"
        src = gp01.build_source(raw)
        self.assertEqual(src[:4], gp01.MAGIC)
        self.assertEqual(struct.unpack("<I", src[4:8])[0], 4)
        expected_crc = zlib.crc32(src[:-4]) & 0xFFFFFFFF
        self.assertEqual(struct.unpack("<I", src[-4:])[0], expected_crc)

    def test_bad_magic(self):
        src = bytearray(gp01.build_source(b"abcd"))
        src[0:4] = b"XXXX"
        with self.assertRaises(GP01Error):
            gp01.validate_source(bytes(src))

    def test_wrong_length_field(self):
        src = bytearray(gp01.build_source(b"abcdefgh"))
        struct.pack_into("<I", src, 4, 5)
        with self.assertRaises(GP01Error):
            gp01.validate_source(bytes(src))

    def test_truncation(self):
        src = gp01.build_source(b"abcdefgh")
        with self.assertRaises(GP01Error):
            gp01.validate_source(src[:-3])
        with self.assertRaises(GP01Error):
            gp01.validate_source(src[:10])

    def test_bad_crc(self):
        src = bytearray(gp01.build_source(b"abcdefgh"))
        src[-1] ^= 0x01
        with self.assertRaises(GP01Error):
            gp01.validate_source(bytes(src))

    def test_trailing_bytes(self):
        src = gp01.build_source(b"abcdefgh") + b"junk"
        with self.assertRaises(GP01Error):
            gp01.validate_source(src)

    def test_length_out_of_bounds(self):
        for bad in (0, 1, gp01.MAX_RAW + 1):
            with self.assertRaises(GP01Error):
                gp01.build_source(b"x" * bad if bad <= gp01.MAX_RAW + 1 else b"x")
        # 直接构造越界长度字段
        head = gp01.MAGIC + struct.pack("<I", gp01.MAX_RAW + 1)
        blob = head + b"xx" + struct.pack("<I", zlib.crc32(head + b"xx"))
        with self.assertRaises(GP01Error):
            gp01.validate_source(blob)

    def test_payload_range(self):
        # 00 80 ff 7f => -32768, +32767 => 65535
        raw = b"\x00\x80\xff\x7f"
        self.assertEqual(gp01.payload_range(raw), 65535)
        rng = random.Random(3)
        big = rng.randbytes(4097)
        vals = struct.unpack("<%dh" % (4096 // 2), big[:4096])
        self.assertEqual(gp01.payload_range(big), max(vals) - min(vals))

    def test_stream_write_equivalence_and_memory(self):
        rng = random.Random(99)
        raw = rng.randbytes(5000)
        path = os.path.join(tempfile.mkdtemp(), "s.gp01")
        with open(path, "w+b") as fh:
            n = gp01.write_source_stream(
                fh, (raw[i:i + 4096] for i in range(0, len(raw), 4096))
            )
        with open(path, "rb") as fh:
            on_disk = fh.read()
        self.assertEqual(n, len(on_disk))
        self.assertEqual(gp01.validate_source(on_disk), raw)
        self.assertEqual(on_disk, gp01.build_source(raw))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
