"""时间区间与精确数值工具。

班次对账的所有权重都按真实时长（秒，整数）计算，数值使用
``fractions.Fraction`` 精确保留，避免 ``10*10 + 20*5`` 这类
时间加权平均被浮点误差污染（题目中的 13 又 1/3 必须精确成立）。
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from fractions import Fraction
from typing import Union

TimeLike = Union[datetime, str]
ValueLike = Union[int, float, str, Fraction, None]

_CLOCK_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$")


def parse_time(value: TimeLike) -> datetime:
    """把 ISO 字符串 / ``HH:MM`` 解析为 datetime；datetime 原样返回。

    不带时区的字符串按 naive 时间处理，要求同一批输入统一使用 naive
    或统一使用带时区时间，不做隐式时区换算。
    """
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        raise TypeError(f"不支持的时间类型: {type(value)!r}")
    text = value.strip()
    clock = _CLOCK_RE.fullmatch(text)
    if clock:
        hour, minute, second = (int(clock.group(i)) for i in (1, 2, 3))
        return datetime(2026, 12, 10, hour, minute, second or 0)
    text = text.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"无法解析时间: {value!r}") from exc


def to_iso(value: datetime) -> str:
    return value.isoformat()


def parse_fraction(value: ValueLike) -> Fraction:
    """把读数解析为精确分数。

    字符串支持 ``"10"``、``"12.5"``、``"40/3"``；浮点经其十进制
    字符串转换（``10.0 -> 10``，``0.1 -> 1/10``），不引入二进制误差。
    """
    if value is None:
        raise ValueError("空值不能解析为数值")
    if isinstance(value, Fraction):
        return value
    if isinstance(value, bool):
        return Fraction(int(value))
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, float):
        return Fraction(str(value))
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("空字符串不能解析为数值")
        return Fraction(text)
    raise TypeError(f"不支持的数值类型: {type(value)!r}")


def fraction_text(value: Fraction | None) -> str | None:
    if value is None:
        return None
    return str(value)


def mixed_number_zh(value: Fraction) -> str:
    """把分数格式化为中文带分数，例如 ``Fraction(40, 3) -> '13又1/3'``。"""
    whole, remainder = divmod(value.numerator, value.denominator)
    if remainder == 0:
        return str(whole)
    if whole == 0:
        return f"{remainder}/{value.denominator}"
    return f"{whole}又{remainder}/{value.denominator}"


def duration_seconds(start: datetime, end: datetime) -> int:
    seconds = (end - start).total_seconds()
    if seconds != int(seconds):
        raise ValueError("区间时长必须是整数秒")
    return int(seconds)


def fmt_clock(value: datetime) -> str:
    """格式化为 ``HH:MM``（秒非零时带秒），用于报告展示。"""
    if value.second or value.microsecond:
        return value.strftime("%H:%M:%S")
    return value.strftime("%H:%M")


def fmt_range_zh(start: datetime, end: datetime) -> str:
    day_cross = start.date() != end.date()
    if day_cross:
        return f"{start.strftime('%m-%d ')}{fmt_clock(start)}~{end.strftime('%m-%d ')}{fmt_clock(end)}"
    return f"{fmt_clock(start)}~{fmt_clock(end)}"


def ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)
