"""端到端传输：迟包、静默降档、回执丢弃、坏件拒绝。"""

import os
import random
import struct
import tempfile
import unittest

from gaugepass import gp01, Link, Station, send, wire


def chunks(data, n=4096):
    for i in range(0, len(data), n):
        yield data[i : i + n]


class EndToEndTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def _station(self, name):
        return Station(os.path.join(self.dir, name))

    def test_full_impairment_192k(self):
        raw = random.Random(9173).randbytes(192 * 1024)
        source = gp01.build_source(raw)
        st = self._station("st1")
        link = Link(st, hold_at=110, push_cap=320)
        ok = send(link, 4242, chunks(source))
        self.assertTrue(ok)
        self.assertLessEqual(link.pushes, 320)
        self.assertEqual(link.mtu, wire.MTU_MIN)
        self.assertTrue(link.held_delivered)
        self.assertEqual(link.receipts_dropped, 1)
        self.assertEqual(st.latest()[0], 4242)
        self.assertEqual(st.latest()[1], 192 * 1024)
        # 全量读回
        size = st.latest()[1]
        back = b"".join(
            st.read(i, min(4096, size - i)) for i in range(0, size, 4096)
        )
        self.assertEqual(back, raw)

    def test_clean_link_no_impairment(self):
        raw = random.Random(1).randbytes(20000)
        source = gp01.build_source(raw)
        st = self._station("st2")
        link = Link(
            st, downgrade=False, hold_one=False, drop_one_receipt=False
        )
        self.assertTrue(send(link, 55, chunks(source)))
        self.assertEqual(link.mtu, wire.MTU_MAX)
        self.assertEqual(link.pushes, _expected_pushes(len(source)))
        self.assertEqual(link.dropped_oversize, 0)

    def test_downgrade_without_hold(self):
        raw = random.Random(2).randbytes(60000)
        source = gp01.build_source(raw)
        st = self._station("st3")
        link = Link(st, hold_at=50, hold_one=False, drop_one_receipt=False)
        self.assertTrue(send(link, 77, chunks(source)))
        self.assertEqual(link.mtu, wire.MTU_MIN)
        self.assertTrue(link.pushes <= 320)
        size = st.latest()[1]
        back = b"".join(
            st.read(i, min(4096, size - i)) for i in range(0, size, 4096)
        )
        self.assertEqual(back, raw)

    def test_bad_source_returns_false(self):
        raw = random.Random(3).randbytes(4096)
        good = gp01.build_source(raw)
        variants = {}
        bad = bytearray(good)
        bad[0:4] = b"XXXX"
        variants["magic"] = bytes(bad)
        bad = bytearray(good)
        bad[-1] ^= 0xFF
        variants["crc"] = bytes(bad)
        bad = bytearray(good)
        struct.pack_into("<I", bad, 4, len(raw) - 4)
        variants["length"] = bytes(bad)
        variants["truncated"] = good[:-10]
        variants["trailing"] = good + b"junk"
        for name, blob in variants.items():
            st = self._station("bad_" + name)
            link = Link(
                st, downgrade=False, hold_one=False, drop_one_receipt=False
            )
            self.assertFalse(
                send(link, 800, chunks(blob)), msg=name
            )
            self.assertIsNone(st.latest(), msg=name)

    def test_late_packet_duplicate_is_idempotent(self):
        # 全故障链路后，再对同一作业重放 FIN 帧不应破坏状态
        raw = random.Random(4).randbytes(30000)
        source = gp01.build_source(raw)
        st = self._station("st4")
        link = Link(st, hold_at=20)
        self.assertTrue(send(link, 909, chunks(source)))
        before = st.latest()
        fin_pkt = wire.encode_packet(
            909,
            len(source) - 50,
            source[-50:],
            fin=True,
            total=len(source),
        )
        rcpt = wire.decode_receipt(st.feed(fin_pkt))
        self.assertTrue(rcpt.fin)
        self.assertFalse(rcpt.rejected)
        self.assertEqual(st.latest(), before)

    def test_chunk_size_validation(self):
        st = self._station("st5")
        link = Link(
            st, downgrade=False, hold_one=False, drop_one_receipt=False
        )
        source = gp01.build_source(b"0123456789")

        def bad_chunks():
            yield b"x" * 4097

        from gaugepass.errors import WireError

        with self.assertRaises(WireError):
            send(link, 1, bad_chunks())
        with self.assertRaises(WireError):
            send(link, 0, chunks(source))
        with self.assertRaises(WireError):
            send(link, 2 ** 32, chunks(source))

    def test_push_cap_enforced(self):
        raw = random.Random(5).randbytes(200000)
        source = gp01.build_source(raw)
        st = self._station("st6")
        # 每包都扣（hold 关闭但持续降档 + 极小 cap）通过极端参数触发
        link = Link(
            st,
            hold_at=1,
            push_cap=5,
            hold_one=False,
            drop_one_receipt=True,
        )
        with self.assertRaises(RuntimeError):
            send(link, 1, chunks(source))
        st.close()


def _expected_pushes(source_len):
    cap = wire.MAX_PAYLOAD
    return (source_len + cap - 1) // cap


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
