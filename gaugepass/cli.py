"""命令行入口。

子命令
------
* ``import-source OUT [--seed 9173] [--size 196608]``
  用 ``Random(seed).randbytes`` 以 4 字节对齐分块流式生成原样，写成
  GP01 源件（逐字节等价于单次 ``randbytes(size)``，堆增量有界）。
* ``demo [--base DIR]``
  实演：受控拒绝坏件、旧件照读、续收好件、192KiB 迟包+降档+丢回执
  传输与降档后读回，并打印真实结果。
* ``selftest``
  运行内置 unittest 套件并传播退出码（失败非零）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import struct
import sys
import tracemalloc
import unittest

from . import gp01
from . import sender as sender_mod
from .link import Link
from .station import Station

DEFAULT_SEED = 9173
DEFAULT_SIZE = 192 * 1024
RNG_CHUNK = 4096  # 4 字节对齐 => 分块 randbytes 与单次逐字节相同


# ----------------------------------------------------------------------
# 工具
# ----------------------------------------------------------------------
def _iter_rng(seed: int, size: int, chunk: int = RNG_CHUNK):
    rng = random.Random(seed)
    remain = size
    while remain:
        n = min(chunk, remain)
        yield rng.randbytes(n)
        remain -= n


def _chunks(data, n=4096):
    for i in range(0, len(data), n):
        yield data[i : i + n]


def _sha256_file(path, limit=None):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        remain = limit if limit is not None else -1
        while remain != 0:
            block = fh.read(4096 if remain < 0 else min(4096, remain))
            if not block:
                break
            h.update(block)
            if remain > 0:
                remain -= len(block)
    return h.hexdigest()


# ----------------------------------------------------------------------
# import-source
# ----------------------------------------------------------------------
def cmd_import_source(args) -> int:
    out = os.path.abspath(args.out)
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    if args.size < gp01.MIN_RAW or args.size > gp01.MAX_RAW:
        print("size 超出 %d..%d" % (gp01.MIN_RAW, gp01.MAX_RAW), file=sys.stderr)
        return 2

    tracemalloc.start()
    tracemalloc.reset_peak()
    with open(out, "w+b") as fh:
        written = gp01.write_source_stream(
            fh, _iter_rng(args.seed, args.size)
        )
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    print("source:   %s" % out)
    print("raw_size: %d" % args.size)
    print("gp01_size:%d" % written)
    print("sha256:   %s" % _sha256_file(out))
    print("mem_peak_delta: %d bytes (limit 131072)" % peak)
    if peak > 128 * 1024:
        print("内存峰值增量超过 128 KiB", file=sys.stderr)
        return 3
    return 0


# ----------------------------------------------------------------------
# demo
# ----------------------------------------------------------------------
def _build_bad_source(raw: bytes, kind: str) -> bytes:
    good = bytearray(gp01.build_source(raw))
    if kind == "magic":
        good[0:4] = b"XXXX"
    elif kind == "crc":
        good[-1] ^= 0xFF
    elif kind == "length":
        struct.pack_into("<I", good, 4, len(raw) - 8)
    elif kind == "trailing":
        return bytes(good) + b"TRAIL"
    return bytes(good)


def _stream_raw_stats(seed: int, size: int):
    """流式生成原样，逐块计算 sha256 与 i16 极差，不持有完整原样。"""
    digest = hashlib.sha256()
    lo, hi = 32767, -32768
    carry = b""
    seen = 0
    for block in _iter_rng(seed, size):
        digest.update(block)
        seen += len(block)
        buf = carry + block
        usable = len(buf) - (len(buf) & 1)
        if usable:
            for (value,) in struct.iter_unpack("<h", buf[:usable]):
                if value < lo:
                    lo = value
                if value > hi:
                    hi = value
        carry = buf[usable:]
    assert seen == size
    return digest.hexdigest(), hi - lo


def _stream_file(path: str, n=4096):
    with open(path, "rb") as fh:
        while True:
            block = fh.read(n)
            if not block:
                break
            yield block


def cmd_demo(args) -> int:
    base = os.path.abspath(args.base)
    prep = os.path.join(base, "prep")
    station_dir = os.path.join(base, "station")
    os.makedirs(prep, exist_ok=True)
    os.makedirs(station_dir, exist_ok=True)
    report = {}

    # 1) 流式备料到备目录（固定 seed，与单次 randbytes 逐字节等价），
    #    同时流式得出原样摘要与极差，全程不持有完整原样
    source_path = os.path.join(prep, "sample.gp01")
    with open(source_path, "w+b") as fh:
        gp01.write_source_stream(
            fh, _iter_rng(DEFAULT_SEED, DEFAULT_SIZE)
        )
    raw_digest, expected_range = _stream_raw_stats(
        DEFAULT_SEED, DEFAULT_SIZE
    )

    station = Station(station_dir)

    # 2) 受控拒绝：四类坏源件在独立台目录上均须 False
    rejection = {}
    small_raw = random.Random(11).randbytes(1024)
    for idx, kind in enumerate(("magic", "length", "crc", "trailing")):
        sub = Station(os.path.join(base, "rej_%s" % kind))
        lk = Link(
            sub,
            downgrade=False,
            hold_one=False,
            drop_one_receipt=False,
        )
        bad = _build_bad_source(small_raw, kind)
        ok = sender_mod.send(lk, 9001 + idx, _chunks(bad))
        rejection[kind] = ok
        sub.close()
    report["reject_bad_returns_false"] = rejection
    assert all(v is False for v in rejection.values())

    # 3) 先送一个好件建立“旧件”
    old_raw = random.Random(12).randbytes(2048)
    old_src = gp01.build_source(old_raw)
    lk_old = Link(
        station, downgrade=False, hold_one=False, drop_one_receipt=False
    )
    assert sender_mod.send(lk_old, 7001, _chunks(old_src)) is True
    report["first_good_job"] = station.latest()[0]

    # 4) 坏件不得影响旧件
    bad_crc = _build_bad_source(old_raw, "crc")
    lk_bad = Link(
        station, downgrade=False, hold_one=False, drop_one_receipt=False
    )
    rejected = sender_mod.send(lk_bad, 7002, _chunks(bad_crc))
    report["bad_rejected_old_kept"] = {
        "send_return": rejected,
        "latest_job_after_reject": station.latest()[0],
        "old_readable": station.read(0, 16) == old_raw[:16],
    }
    assert rejected is False
    assert station.latest()[0] == 7001

    # 5) 全故障链路：第110包扣后降档 + 丢一回执 + push<=320。
    #    源件从备目录流式读取，不整体进堆；度量发送阶段堆峰值。
    impaired = Link(
        station,
        hold_at=110,
        push_cap=320,
        downgrade=True,
        hold_one=True,
        drop_one_receipt=True,
    )
    tracemalloc.start()
    tracemalloc.reset_peak()
    ok = sender_mod.send(
        impaired, 7003, _stream_file(source_path)
    )
    _, send_peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    report["impaired_transfer"] = {
        "accepted": ok,
        "heap_peak_bytes": send_peak,
        **impaired.stats(),
    }
    assert ok is True
    assert impaired.pushes <= 320
    assert send_peak <= 128 * 1024

    # 6) 降档读回：latest + 分块 read 流式摘要，与备料摘要逐位比对
    job, raw_size, value_range = station.latest()
    readback_digest = hashlib.sha256()
    for i in range(0, raw_size, 4096):
        readback_digest.update(station.read(i, min(4096, raw_size - i)))
    report["readback"] = {
        "job": job,
        "raw_size": raw_size,
        "range": value_range,
        "range_matches_stream": value_range == expected_range,
        "sha256_matches": readback_digest.hexdigest() == raw_digest,
    }
    assert raw_size == DEFAULT_SIZE
    assert value_range == expected_range
    assert readback_digest.hexdigest() == raw_digest

    station.close()
    print(json.dumps(report, indent=2, ensure_ascii=False))
    print("DEMO OK")
    return 0


# ----------------------------------------------------------------------
# selftest
# ----------------------------------------------------------------------
def cmd_selftest(args) -> int:
    loader = unittest.TestLoader()
    suite = loader.discover(
        start_dir=os.path.join(os.path.dirname(__file__), "..", "tests"),
        top_level_dir=os.path.join(os.path.dirname(__file__), ".."),
    )
    runner = unittest.TextTestRunner(verbosity=args.verbosity)
    result = runner.run(suite)
    return 0 if result.wasSuccessful() else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="gaugepass", description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)

    p_imp = sub.add_parser("import-source", help="流式备料到备目录")
    p_imp.add_argument("out")
    p_imp.add_argument("--seed", type=int, default=DEFAULT_SEED)
    p_imp.add_argument("--size", type=int, default=DEFAULT_SIZE)
    p_imp.set_defaults(func=cmd_import_source)

    p_demo = sub.add_parser("demo", help="实演拒绝/续收/降档读回")
    p_demo.add_argument("--base", default=os.path.join(".", "demo_data"))
    p_demo.set_defaults(func=cmd_demo)

    p_test = sub.add_parser("selftest", help="运行内置测试")
    p_test.add_argument("-v", "--verbosity", type=int, default=2)
    p_test.set_defaults(func=cmd_selftest)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
