"""可注入时钟，让回归场景的时间与顺序确定可复现。"""

from __future__ import annotations

import datetime as _dt


class Clock:
    """实时时钟（默认）。"""

    def now(self) -> _dt.datetime:
        return _dt.datetime.now()

    def iso(self) -> str:
        return self.now().replace(microsecond=0).isoformat()


class FixedClock(Clock):
    """固定起点、可手动推进的时钟；场景与测试专用。"""

    def __init__(self, start: _dt.datetime | str = '2026-12-11T08:00:00'):
        if isinstance(start, str):
            start = _dt.datetime.fromisoformat(start)
        self._now = start

    def now(self) -> _dt.datetime:
        return self._now

    def set(self, value: _dt.datetime | str) -> 'FixedClock':
        if isinstance(value, str):
            value = _dt.datetime.fromisoformat(value)
        self._now = value
        return self

    def advance(self, seconds: float = 60) -> 'FixedClock':
        self._now = self._now + _dt.timedelta(seconds=seconds)
        return self

    def tick(self, seconds: float = 60) -> _dt.datetime:
        self.advance(seconds)
        return self._now
