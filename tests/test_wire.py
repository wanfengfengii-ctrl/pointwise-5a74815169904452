"""公开线格式编解码测试。"""

import unittest

from gaugepass import wire
from gaugepass.errors import WireError


class WireTests(unittest.TestCase):
    def test_packet_roundtrip(self):
        payload = bytes(range(200))
        pkt = wire.encode_packet(7, 1234, payload)
        self.assertEqual(len(pkt), wire.PACKET_HEADER + 200)
        decoded = wire.decode_packet(pkt)
        self.assertFalse(decoded.fin)
        self.assertEqual(decoded.job, 7)
        self.assertEqual(decoded.offset, 1234)
        self.assertEqual(decoded.payload, payload)
        self.assertEqual(decoded.total, 0)

    def test_fin_packet(self):
        pkt = wire.encode_packet(9, 1900, b"tail", fin=True, total=1904)
        decoded = wire.decode_packet(pkt)
        self.assertTrue(decoded.fin)
        self.assertEqual(decoded.total, 1904)

    def test_receipt_roundtrip(self):
        for fin, rej in ((False, False), (True, False), (True, True)):
            r = wire.encode_receipt(42, 1234, fin=fin, rejected=rej)
            self.assertEqual(len(r), wire.RECEIPT_HEADER)
            d = wire.decode_receipt(r)
            self.assertEqual(d.job, 42)
            self.assertEqual(d.ack, 1234)
            self.assertEqual(d.fin, fin)
            self.assertEqual(d.rejected, rej)

    def test_mtu_limits(self):
        good = b"x" * wire.MAX_PAYLOAD
        wire.decode_packet(wire.encode_packet(1, 0, good))
        with self.assertRaises(WireError):
            wire.encode_packet(1, 0, b"x" * (wire.MAX_PAYLOAD + 1))

    def test_malformed_packets(self):
        base = wire.encode_packet(5, 0, b"hello")
        # 坏魔数
        bad = bytearray(base)
        bad[0:2] = b"XX"
        with self.assertRaises(WireError):
            wire.decode_packet(bytes(bad))
        # 错误版本
        bad = bytearray(base)
        bad[2] = 9
        with self.assertRaises(WireError):
            wire.decode_packet(bytes(bad))
        # 保留标志位
        bad = bytearray(base)
        bad[3] = 0x80
        with self.assertRaises(WireError):
            wire.decode_packet(bytes(bad))
        # job=0
        with self.assertRaises(WireError):
            wire.encode_packet(0, 0, b"x")
        # 长度不符
        with self.assertRaises(WireError):
            wire.decode_packet(base + b"extra")
        with self.assertRaises(WireError):
            wire.decode_packet(base[:-1])
        # 空载荷
        with self.assertRaises(WireError):
            wire.encode_packet(1, 0, b"")
        # 非 FIN 携带 total
        with self.assertRaises(WireError):
            wire.encode_packet(1, 0, b"x", total=99)
        # 过短
        with self.assertRaises(WireError):
            wire.decode_packet(b"GP")
        # 垃圾字节
        self.assertIsNone(_feed_garbage())

    def test_malformed_receipts(self):
        with self.assertRaises(WireError):
            wire.decode_receipt(b"GK" + b"\x00" * 9)
        good = wire.encode_receipt(1, 10)
        bad = bytearray(good)
        bad[0:2] = b"XX"
        with self.assertRaises(WireError):
            wire.decode_receipt(bytes(bad))


def _feed_garbage():
    from gaugepass import Station
    import tempfile

    st = Station(tempfile.mkdtemp())
    return st.feed(b"totally not a packet")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
