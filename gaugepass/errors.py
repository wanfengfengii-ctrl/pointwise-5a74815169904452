"""gaugepass 异常层级。"""


class GaugeError(Exception):
    """本包所有异常的基类。"""


class GP01Error(GaugeError):
    """GP01 源件结构或校验失败。"""


class WireError(GaugeError):
    """线包 / 回执结构不合法。"""
