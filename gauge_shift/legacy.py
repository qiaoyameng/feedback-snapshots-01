"""调度日报旧口径：直接对抓取行求算术平均。

本模块**不是**正确的班次统计实现，只用于复现题目指出的两类失真，
并与 :mod:`gauge_shift.reconcile` 的按时长加权口径对照：

- 不同库区 Gauge 采样频率不同，密集采样站在同一峰值平台上贡献更多
  行，算术平均被采得密的站放大；
- 停采期间没有行，若用 ``0`` 补行或把缺失当零，会把“无观测”误算成
  积压为零。

正确口径见 :func:`gauge_shift.reconcile.reconcile`：以签认值的有效
时段为权重，停采单独归类，冲突留待核。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction
from typing import Iterable, Sequence

from .timeutil import parse_fraction


@dataclass(frozen=True)
class RawRow:
    """一条原始抓取行（采样点）。"""

    device_id: str
    source_id: str
    timestamp: datetime
    value: Fraction

    def __init__(
        self,
        device_id: str,
        source_id: str,
        timestamp: datetime,
        value: object,
    ) -> None:
        object.__setattr__(self, "device_id", device_id)
        object.__setattr__(self, "source_id", source_id)
        object.__setattr__(self, "timestamp", timestamp)
        object.__setattr__(self, "value", parse_fraction(value))


def naive_row_average(rows: Iterable[RawRow]) -> Fraction | None:
    """对所有抓取行直接求算术平均（频率越高权重越大）。"""
    materialized = list(rows)
    if not materialized:
        return None
    total = sum((row.value for row in materialized), Fraction(0))
    return total / len(materialized)


def naive_row_average_by_device(rows: Iterable[RawRow]) -> dict[str, Fraction]:
    """按设备直接平均抓取行；跨设备再按行数等权混合（同样失真）。"""
    grouped: dict[str, list[RawRow]] = {}
    for row in rows:
        grouped.setdefault(row.device_id, []).append(row)
    return {
        device_id: sum((row.value for row in device_rows), Fraction(0))
        / len(device_rows)
        for device_id, device_rows in grouped.items()
    }


def zero_fill_stops(
    rows: Sequence[RawRow], stop_intervals: Sequence[tuple[datetime, datetime]]
) -> list[RawRow]:
    """旧报表的错误补零：把停采区间按整段补成值为 0 的行。

    仅用于演示“停采被当成零”的错误，新口径绝不调用此函数。
    """
    filled = list(rows)
    for start, end in stop_intervals:
        filled.append(
            RawRow(
                device_id="UNKNOWN",
                source_id="zero-fill",
                timestamp=start,
                value=0,
            )
        )
        filled.append(
            RawRow(
                device_id="UNKNOWN",
                source_id="zero-fill",
                timestamp=end,
                value=0,
            )
        )
    return filled
