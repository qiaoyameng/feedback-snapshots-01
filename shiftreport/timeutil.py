"""时间口径工具。

班报的所有归属判断一律先落到 UTC 纪元秒（``utc_epoch``），
墙钟字符串只用于展示。带明确偏移的工单可以唯一换算；
缺偏移的来件 ``utc_epoch=None``，只能进入待核，不得猜测归属。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

WALL_FMT = "%Y-%m-%d %H:%M"


def parse_offset_timestamp(text: str) -> int:
    """解析带偏移（或 ``Z``）的 ISO 时间，返回 UTC 纪元秒。"""
    normalized = text.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    moment = datetime.fromisoformat(normalized)
    if moment.tzinfo is None:
        raise ValueError(f"时间 {text!r} 缺少偏移，无法换算 UTC")
    return int(moment.astimezone(timezone.utc).timestamp())


def wall_with_offset_to_epoch(wall: str, offset_minutes: int) -> int:
    """把 naive 墙钟 ``YYYY-MM-DD HH:MM`` 与明确偏移合成 UTC 纪元秒。"""
    moment = datetime.strptime(wall, WALL_FMT).replace(
        tzinfo=timezone(timedelta(minutes=offset_minutes))
    )
    return int(moment.astimezone(timezone.utc).timestamp())


def epoch_to_utc_iso(epoch: int) -> str:
    """UTC 纪元秒 -> ``2026-11-01T05:30:00Z``。"""
    return (
        datetime.fromtimestamp(epoch, tz=timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def offset_label(offset_minutes: Optional[int]) -> str:
    if offset_minutes is None:
        return "缺偏移"
    sign = "+" if offset_minutes >= 0 else "-"
    total = abs(offset_minutes)
    return f"UTC{sign}{total // 60:02d}:{total % 60:02d}"


def fixed_clock(text: str) -> str:
    """把场景脚本里的固定时刻统一成带偏移 ISO 字符串（仅用于审计/出件展示）。"""
    return text
