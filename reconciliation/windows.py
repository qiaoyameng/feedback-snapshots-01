"""Inclusive date windows used by paper slips and message queries."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any


def parse_date(value: date | datetime | str) -> date:
    """Normalize a date-like value (``date``/``datetime``/ISO string)."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return date.fromisoformat(value.strip())
    raise TypeError(f"unsupported date value: {value!r}")

@dataclass(frozen=True, order=True)
class DateWindow:
    """Inclusive range of calendar days."""

    start: date
    end: date

    def __post_init__(self) -> None:
        if self.start > self.end:
            raise ValueError(f"invalid window: start {self.start} after end {self.end}")

    @classmethod
    def from_strings(cls, start: str, end: str) -> DateWindow:
        return cls(date.fromisoformat(start), date.fromisoformat(end))

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DateWindow:
        return cls(parse_date(data["start"]), parse_date(data["end"]))

    @property
    def start_iso(self) -> str:
        return self.start.isoformat()

    @property
    def end_iso(self) -> str:
        return self.end.isoformat()

    def contains(self, value: date | datetime | str) -> bool:
        day = parse_date(value)
        return self.start <= day <= self.end

    def overlaps(self, other: DateWindow) -> bool:
        return self.start <= other.end and other.start <= self.end

    def intersection(self, other: DateWindow) -> DateWindow | None:
        start = max(self.start, other.start)
        end = min(self.end, other.end)
        if start > end:
            return None
        return DateWindow(start, end)

    def days(self) -> int:
        return (self.end - self.start).days + 1

    def to_dict(self) -> dict[str, str]:
        return {"start": self.start_iso, "end": self.end_iso, "days": self.days()}
