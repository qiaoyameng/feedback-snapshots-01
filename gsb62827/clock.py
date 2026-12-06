"""Controlled clock for the GSB-62827 dispatch scenario.

The scenario is deterministic: every timestamp comes from a :class:`FakeClock`
instead of the wall clock, so budget changes, dispatch times and next-run
times can be reproduced exactly.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Protocol

#: Fixed scenario anchor: 2026-12-07 08:00:00 UTC (the duty shift start).
ANCHOR_DT = datetime(2026, 12, 7, 8, 0, 0, tzinfo=timezone.utc)
T0: float = ANCHOR_DT.timestamp()

#: Standard subscription check cadence.
INTERVAL = 1800.0

#: Per-site cooldown / retry delay after an interrupted or failed fetch.
COOLDOWN = 900.0

#: Dispatch seats available to one scheduler tick.
SEATS_PER_TICK = 2


class Clock(Protocol):
    """Minimal clock protocol used by the scheduler."""

    def now(self) -> float:
        """Return the current epoch-seconds value."""


class FakeClock:
    """A clock that only moves when explicitly advanced."""

    def __init__(self, start: float = T0) -> None:
        self._now = float(start)

    def now(self) -> float:
        return self._now

    def advance(self, seconds: float) -> float:
        """Move the clock forward by ``seconds`` and return the new time."""
        self._now += float(seconds)
        return self._now

    def set(self, value: float) -> None:
        """Jump the clock to an absolute epoch value."""
        self._now = float(value)


def format_ts(ts: float) -> str:
    """Format an epoch timestamp as a full UTC timestamp."""
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S UTC"
    )


def format_hm(ts: float) -> str:
    """Format an epoch timestamp as ``HH:MM:SS`` (UTC)."""
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%H:%M:%S")


def format_delta(seconds: float) -> str:
    """Format a duration in seconds as ``Nh Nm`` / ``Nm Ns``."""
    seconds = int(round(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h{minutes:02d}m"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"
