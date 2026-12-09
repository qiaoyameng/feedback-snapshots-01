"""Input records for the shift-level packaging report.

The model deliberately keeps raw observations separate from any derived rate.
A report can therefore always point back to the captures behind a row.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, Mapping, Optional, Sequence, Tuple


class ReportError(ValueError):
    """Raised when report input is inconsistent or unusable."""


def _require_text(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ReportError(f"{field_name} must be a non-empty string")
    return value


def _require_int(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ReportError(f"{field_name} must be an integer")
    if value < 0:
        raise ReportError(f"{field_name} must not be negative")
    return value


def _parse_timestamp(value: object, field_name: str) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ReportError(f"{field_name} must not be empty")
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ReportError(
                f"{field_name} must be an ISO-8601 date or datetime: {value!r}"
            ) from exc
    else:
        raise ReportError(f"{field_name} must be an ISO-8601 string or datetime")
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _timestamp_text(value: datetime) -> str:
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.isoformat(timespec="seconds")


@dataclass(frozen=True)
class Capture:
    """One raw collection result for a line, shift, category, and window.

    ``complete`` means the capture covers the whole comparison window. Partial
    captures are shards; several shards for the same key are summed. A complete
    capture replaces all partial shards for that key. This is what prevents a
    late partial backfill from silently becoming a fact.
    """

    capture_id: str
    line: str
    shift: str
    category: str
    jobs: int
    timeouts: int
    received_at: datetime
    window: str = ""
    complete: bool = True
    source: str = "live"

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "capture_id", _require_text(self.capture_id, "capture_id")
        )
        object.__setattr__(self, "line", _require_text(self.line, "line"))
        object.__setattr__(self, "shift", _require_text(self.shift, "shift"))
        object.__setattr__(
            self, "category", _require_text(self.category, "category")
        )
        object.__setattr__(self, "jobs", _require_int(self.jobs, "jobs"))
        object.__setattr__(
            self, "timeouts", _require_int(self.timeouts, "timeouts")
        )
        if self.timeouts > self.jobs:
            raise ReportError(
                f"{self.capture_id}: timeouts ({self.timeouts}) exceeds jobs "
                f"({self.jobs})"
            )
        if self.jobs == 0 and self.timeouts != 0:
            raise ReportError(f"{self.capture_id}: zero jobs cannot have timeouts")
        received = self.received_at
        if not isinstance(received, datetime):
            received = _parse_timestamp(received, "received_at")
        elif received.tzinfo is not None:
            received = received.astimezone(timezone.utc).replace(tzinfo=None)
        object.__setattr__(self, "received_at", received)
        if not isinstance(self.window, str):
            raise ReportError("window must be a string")
        object.__setattr__(self, "window", self.window.strip() or self.shift)
        object.__setattr__(self, "source", _require_text(self.source, "source"))

    @property
    def rate(self) -> Optional[float]:
        if self.jobs == 0:
            return None
        return self.timeouts / self.jobs

    def to_dict(self) -> Dict[str, Any]:
        return {
            "capture_id": self.capture_id,
            "line": self.line,
            "shift": self.shift,
            "category": self.category,
            "jobs": self.jobs,
            "timeouts": self.timeouts,
            "received_at": _timestamp_text(self.received_at),
            "window": self.window,
            "complete": self.complete,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Capture":
        try:
            return cls(
                capture_id=data["capture_id"],
                line=data["line"],
                shift=data["shift"],
                category=data["category"],
                jobs=data["jobs"],
                timeouts=data["timeouts"],
                received_at=_parse_timestamp(data["received_at"], "received_at"),
                window=data.get("window", ""),
                complete=data.get("complete", True),
                source=data.get("source", "live"),
            )
        except KeyError as exc:
            raise ReportError(f"capture is missing {exc.args[0]!r}") from exc


@dataclass(frozen=True)
class ShiftSchedule:
    """Ordered shifts and the first shift on which each line was changed.

    ``changeovers`` is intentionally per line. A fixed "B is a control" flag
    would reproduce the stale-control bug after B changes.
    """

    order: Tuple[str, ...]
    changeovers: Mapping[str, str] = field(default_factory=dict)
    night_shifts: Tuple[str, ...] = ()
    lines: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.order:
            raise ReportError("shift order must contain at least one shift")
        if len(set(self.order)) != len(self.order):
            raise ReportError("shift order contains duplicate shifts")
        unknown = set(self.changeovers.values()) - set(self.order)
        if unknown:
            raise ReportError(
                "changeover references unknown shifts: " + ", ".join(sorted(unknown))
            )
        unknown_night = set(self.night_shifts) - set(self.order)
        if unknown_night:
            raise ReportError(
                "night_shifts references unknown shifts: "
                + ", ".join(sorted(unknown_night))
            )
        if len(set(self.lines)) != len(self.lines):
            raise ReportError("lines contains duplicates")

    @property
    def shift_positions(self) -> Dict[str, int]:
        return {shift: index for index, shift in enumerate(self.order)}

    def shift_index(self, shift: str) -> int:
        try:
            return self.shift_positions[shift]
        except KeyError as exc:
            raise ReportError(f"unknown shift {shift!r}") from exc

    def is_changed(self, line: str, shift: str) -> bool:
        effective = self.changeovers.get(line)
        if effective is None:
            return False
        return self.shift_index(shift) >= self.shift_index(effective)

    def before_shifts(self, line: str) -> Tuple[str, ...]:
        effective = self.changeovers.get(line)
        if effective is None:
            return self.order
        return self.order[: self.shift_index(effective)]

    def lines_for(self, shift: str) -> Tuple[str, ...]:
        if self.lines:
            return self.lines
        return tuple(sorted(self.changeovers))

    def changed_lines(self, shift: str) -> Tuple[str, ...]:
        return tuple(
            line for line in self.lines_for(shift)
            if self.is_changed(line, shift)
        )

    def unchanged_lines(self, shift: str) -> Tuple[str, ...]:
        return tuple(
            line for line in self.lines_for(shift)
            if not self.is_changed(line, shift)
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "order": list(self.order),
            "changeovers": dict(self.changeovers),
            "night_shifts": list(self.night_shifts),
            "lines": list(self.lines),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ShiftSchedule":
        try:
            return cls(
                order=tuple(data["order"]),
                changeovers=dict(data.get("changeovers", {})),
                night_shifts=tuple(data.get("night_shifts", ())),
                lines=tuple(data.get("lines", ())),
            )
        except KeyError as exc:
            raise ReportError(f"schedule is missing {exc.args[0]!r}") from exc


@dataclass(frozen=True)
class ReportPolicy:
    """Rules that affect what may be called publishable evidence."""

    min_jobs: int = 30
    require_complete_window: bool = True

    def __post_init__(self) -> None:
        if isinstance(self.min_jobs, bool) or not isinstance(self.min_jobs, int):
            raise ReportError("min_jobs must be an integer")
        if self.min_jobs < 0:
            raise ReportError("min_jobs must not be negative")
        if not isinstance(self.require_complete_window, bool):
            raise ReportError("require_complete_window must be a bool")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "min_jobs": self.min_jobs,
            "require_complete_window": self.require_complete_window,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ReportPolicy":
        return cls(
            min_jobs=data.get("min_jobs", 30),
            require_complete_window=data.get("require_complete_window", True),
        )


def normalize_captures(
    captures: Iterable[Capture], schedule: ShiftSchedule
) -> Tuple[Capture, ...]:
    """Validate captures and return them in a deterministic order."""
    result = []
    seen = set()
    for capture in captures:
        if not isinstance(capture, Capture):
            raise ReportError("captures must be Capture instances")
        if capture.capture_id in seen:
            raise ReportError(f"duplicate capture_id {capture.capture_id!r}")
        seen.add(capture.capture_id)
        if capture.shift not in schedule.shift_positions:
            raise ReportError(
                f"{capture.capture_id}: shift {capture.shift!r} is not in the "
                "shift order"
            )
        result.append(capture)
        if schedule.lines:
            unknown_lines = {capture.line for capture in result} - set(schedule.lines)
            if unknown_lines:
                raise ReportError(
                    "captures reference lines missing from schedule: "
                    + ", ".join(sorted(unknown_lines))
                )
    else:
        known_lines = set(schedule.changeovers)
        unknown_lines = {capture.line for capture in result} - known_lines
        if unknown_lines:
            raise ReportError(
                "captures reference lines missing from schedule: "
                + ", ".join(sorted(unknown_lines))
            )
    result.sort(
        key=lambda item: (
            schedule.shift_index(item.shift),
            item.category,
            item.line,
            item.capture_id,
        )
    )
    return tuple(result)


def coalesce_partial_captures(
    captures: Sequence[Capture],
) -> Tuple[Tuple[Capture, ...], Tuple[Dict[str, Any], ...]]:
    """Resolve captures with the same (line, shift, category, window).

    Returns the effective captures and an audit list for every input capture.
    A complete capture wins over partial shards; the latest complete capture
    wins over older complete captures. Partial shards are only summed when no
    complete capture exists, and the resulting window stays marked partial.
    """
    groups: Dict[Tuple[str, str, str, str], list[Capture]] = {}
    for capture in captures:
        key = (capture.line, capture.shift, capture.category, capture.window)
        groups.setdefault(key, []).append(capture)

    effective: list[Capture] = []
    audit: list[Dict[str, Any]] = []
    for key in sorted(groups, key=lambda item: (
        item[1], item[2], item[0], item[3],
    )):
        group = groups[key]
        complete = [capture for capture in group if capture.complete]
        if complete:
            winner = max(
                complete,
                key=lambda capture: (capture.received_at, capture.capture_id),
            )
            effective.append(winner)
            for capture in group:
                if capture is winner:
                    audit.append(_audit_row(capture, True, "effective_complete"))
                elif capture.complete:
                    audit.append(_audit_row(capture, False, "superseded_complete"))
                else:
                    audit.append(
                        _audit_row(capture, False, "partial_shard_below_complete")
                    )
        else:
            jobs = sum(capture.jobs for capture in group)
            timeouts = sum(capture.timeouts for capture in group)
            if timeouts > jobs:
                raise ReportError(
                    f"partial shards for {key!r} have more timeouts than jobs"
                )
            shard = Capture(
                capture_id="+".join(sorted(capture.capture_id for capture in group)),
                line=key[0],
                shift=key[1],
                category=key[2],
                jobs=jobs,
                timeouts=timeouts,
                received_at=max(capture.received_at for capture in group),
                window=key[3],
                complete=False,
                source="partial-shards",
            )
            effective.append(shard)
            for capture in group:
                audit.append(_audit_row(capture, True, "partial_shard_summed"))
    effective.sort(
        key=lambda item: (item.shift, item.category, item.line, item.capture_id)
    )
    audit.sort(key=lambda row: row["capture_id"])
    return tuple(effective), tuple(audit)


def _audit_row(capture: Capture, included: bool, reason: str) -> Dict[str, Any]:
    row = capture.to_dict()
    row["included"] = included
    row["reason"] = reason
    return row


def parse_captures(data: Sequence[Mapping[str, Any]]) -> Tuple[Capture, ...]:
    return tuple(Capture.from_dict(item) for item in data)
