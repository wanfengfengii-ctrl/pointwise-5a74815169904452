"""gaugepass —— 水工站迟包重计测压传输协议参考实现。

公开接口：
    send(link, job, chunks) -> bool
    Station(directory).feed(packet) / latest() / read(offset, n)
    Link(station, ...)
    build_source / write_source_stream  （GP01 源件备料）

公开线格式见 ``gaugepass.wire`` 与项目 README。
"""

from .errors import GaugeError, GP01Error, WireError
from .gp01 import (
    MAGIC,
    MIN_RAW,
    MAX_RAW,
    GP01_HEADER,
    GP01_TRAILER,
    MAX_SOURCE_SIZE,
    build_source,
    write_source_stream,
    validate_source,
    payload_range,
)
from .station import Station
from .link import Link
from .sender import send

__all__ = [
    "send",
    "Station",
    "Link",
    "GaugeError",
    "GP01Error",
    "WireError",
    "MAGIC",
    "MIN_RAW",
    "MAX_RAW",
    "GP01_HEADER",
    "GP01_TRAILER",
    "MAX_SOURCE_SIZE",
    "build_source",
    "write_source_stream",
    "validate_source",
    "payload_range",
]

__version__ = "1.0.0"
