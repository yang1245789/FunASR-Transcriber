"""字幕工厂（Subtitle Factory）核心逻辑。

设计原则：
- 本包只放纯逻辑与网络客户端，尽量不依赖 torch / PyQt6，方便单测。
- 重依赖（FunASR 推理）隔离在 App/subtitle_batch.py，由 GUI 以子进程调用。
"""

__version__ = "0.1.0"
