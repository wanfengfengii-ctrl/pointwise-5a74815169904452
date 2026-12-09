# gaugepass

水工站「降档后迟包重计测压」可靠传输参考实现。纯 Python 标准库，无第三方依赖。

## 模型与术语

* **GP01 源件**（公开文件格式，全部小端）：

  | 偏移 | 尺寸 | 字段 |
  |---|---|---|
  | 0 | 4 | 魔数 `b"GP01"` |
  | 4 | 4 | u32 原样长度 `L`（2 ≤ L ≤ 262144） |
  | 8 | L | 原样字节（i16 小端样本序列，按字节承载） |
  | 8+L | 4 | u32 CRC32，校验其之前的全部字节 |

  末尾不足一对的零头字节不参与 i16 极差。`00 80 ff 7f` → 样本
  `-32768, +32767` → 极差 `65535`。

* **数据包 / 回执线格式**：见 [`gaugepass/wire.py`](gaugepass/wire.py) 顶部文档。
  数据包固定 22 字节头 + 载荷（最大 1178，整包 ≤1200）；回执固定 12 字节。
* **链路**：上限 1200B，可静默降至 576B，超限包直接丢弃；可在降档当刻
  扣下一个合规包（迟包），在降档后首个合规新包后补投；可丢一回执。
* **接收台**：目录化重组，待验原样仅一个 spool；坏线包返回 `None` 且不写字节，
  因而不可能促成验收；坏源件（坏魔数/错长/截断/错 CRC/尾随）拒绝并保留旧件。

## 公开接口

```python
from gaugepass import send, Station, Link

station = Station("./station_dir")
link = Link(station, hold_at=110, push_cap=320)   # 默认开启全部故障
ok = send(link, job, chunks)        # chunks: 每片 <=4096 字节的迭代器
job, raw_size, value_range = station.latest()    # 无件返回 None
part = station.read(offset, n)      # n <= 4096；无件或越界抛 ValueError
```

* `send(link, job, chunks) -> bool`：单遍消费、stop-and-wait、静默自适应
  降档；好件在**同一次 send** 验收通过返回 `True`，源件被拒返回 `False`。
  `job` 必须是唯一正 u32。
* `Station(directory).feed(packet) -> bytes | None`：合法包给回执，坏包给 `None`。
* `link.push(packet) -> list[bytes]`：发一个 bytes 包，返回本轮回执列表。

## 内存纪律

* 发送方不缓冲整个源件，只有小块残片 + 一个在途帧 + 有界待发窗口。
* 备料 `write_source_stream` 流式落盘；`Random(seed).randbytes` 以 4 字节
  对齐分块生成，与单次 `randbytes(n)` **逐字节相同**（已测试）。
* 接收台在 spool 文件上 seek/write，CRC 与极差均按 ≤4 KiB 块流式计算。
* 192 KiB 场景实测：备料 tracemalloc 峰值增量约 20 KiB，发送阶段约 26 KiB，
  均 ≤128 KiB。

## 命令行

```bash
# 流式备料到备目录（默认 seed=9173, 192KiB），打印内存峰值
python3 -B -m gaugepass.cli import-source ./prep/sample.gp01

# 实演：拒坏、旧件照读、续收好件、第110包扣后降档+丢回执、降档读回
python3 -B -m gaugepass.cli demo --base ./demo_data

# 内置自检（失败退出码非零）
python3 -B -m gaugepass.cli selftest
```

## 测试

```bash
python3 -B -m unittest discover -s tests
```

覆盖：GP01 五类坏件、线格式编解码与畸形包、乱序/重复/迟包幂等、
坏件拒绝与旧件照读续收、192 KiB 全故障端到端（push≤320）、内存与边界。
