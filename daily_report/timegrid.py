"""Local-shift day windows with DST-safe real-instant handling.

The daily report is keyed by *device + local shift day*.  A shift day is an
interval of real UTC instants that starts at a configurable local anchor
(by default 08:00 local) and ends at the same anchor on the next local
calendar day.  With this convention a night shift that starts at 20:00 on
calendar date ``D`` and ends at 08:00 on ``D+1`` belongs to shift date
``D`` and stays inside one day account.

All arithmetic is performed on timezone-aware UTC datetimes.  Local wall
clock labels are only used to *derive* windows and to render display
strings, so a DST fall-back (where one wall hour repeats) never produces
two overlapping UTC intervals that naive wall-clock comparison would
merge or double count.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

UTC = timezone.utc


def as_utc(value: datetime) -> datetime:
    """Normalize a datetime to aware UTC.

    BSON Date values decoded by PyMongo (without ``tz_aware=True``) come
    back as naive datetimes representing UTC; treat naive values as UTC.
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def to_iso(value: datetime) -> str:
    """Render a UTC instant as a canonical ISO-8601 string with ``Z``."""
    return as_utc(value).isoformat().replace("+00:00", "Z")


def parse_instant(value: datetime | str | int | float) -> datetime:
    """Accept datetimes, ISO-8601 strings (trailing ``Z``) or epoch seconds."""
    if isinstance(value, datetime):
        return as_utc(value)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=UTC)
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    return as_utc(parsed)


@dataclass(frozen=True)
class TimeWindow:
    """Half-open ``[start_utc, end_utc)`` interval of one local shift day."""

    shift_date: date
    timezone_name: str
    anchor_hour: int
    anchor_minute: int
    start_utc: datetime
    end_utc: datetime

    @property
    def key(self) -> str:
        return self.shift_date.isoformat()

    @property
    def window_ms(self) -> int:
        return int((self.end_utc - self.start_utc).total_seconds() * 1000)

    @property
    def window_seconds(self) -> float:
        return (self.end_utc - self.start_utc).total_seconds()

    def contains(self, instant: datetime) -> bool:
        instant = as_utc(instant)
        return self.start_utc <= instant < self.end_utc

    def wall_start_label(self) -> str:
        return self.start_utc.astimezone(ZoneInfo(self.timezone_name)).isoformat()

    def wall_end_label(self) -> str:
        return self.end_utc.astimezone(ZoneInfo(self.timezone_name)).isoformat()


@dataclass(frozen=True)
class ShiftSchedule:
    """Local shift-day schedule for one device.

    ``anchor_hour``/``anchor_minute`` is the local wall time at which a
    shift day begins.  The default 08:00 makes the shift day cover the
    day shift (08:00-20:00) and the crossing-midnight night shift
    (20:00-08:00 next day) as one account.  Set ``anchor_hour=0`` for a
    calendar-midnight boundary.
    """

    timezone_name: str = "UTC"
    anchor_hour: int = 8
    anchor_minute: int = 0

    def __post_init__(self) -> None:
        if not 0 <= self.anchor_hour <= 23:
            raise ValueError("anchor_hour must be in [0, 23]")
        if not 0 <= self.anchor_minute <= 59:
            raise ValueError("anchor_minute must be in [0, 59]")
        # Validate the zone name eagerly.
        ZoneInfo(self.timezone_name)

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone_name)

    def window_for_date(self, shift_date: date) -> TimeWindow:
        """Return the UTC half-open window for local shift date ``shift_date``."""
        start_local = datetime.combine(
            shift_date, time(self.anchor_hour, self.anchor_minute), tzinfo=self.tz
        )
        end_date = shift_date + timedelta(days=1)
        end_local = datetime.combine(
            end_date, time(self.anchor_hour, self.anchor_minute), tzinfo=self.tz
        )
        return TimeWindow(
            shift_date=shift_date,
            timezone_name=self.timezone_name,
            anchor_hour=self.anchor_hour,
            anchor_minute=self.anchor_minute,
            start_utc=start_local.astimezone(UTC),
            end_utc=end_local.astimezone(UTC),
        )

    def windows_for_dates(self, dates: list[date] | tuple[date, ...]) -> list[TimeWindow]:
        return [self.window_for_date(day) for day in dates]

    def dates_between(self, first: date, last: date) -> list[date]:
        """All shift dates from ``first`` through ``last`` inclusive."""
        if last < first:
            first, last = last, first
        count = (last - first).days
        return [first + timedelta(days=i) for i in range(count + 1)]

    def windows_intersecting(self, start_utc: datetime, end_utc: datetime) -> list[TimeWindow]:
        """Return every shift window intersecting ``[start_utc, end_utc)``.

        The candidate date range is derived from the local wall-clock
        span with a one-day margin so an interval that sits before the
        anchor on its local calendar date is still assigned to the
        correct (previous) shift day.
        """
        start_utc = as_utc(start_utc)
        end_utc = as_utc(end_utc)
        if end_utc <= start_utc:
            return []
        local_start = start_utc.astimezone(self.tz)
        local_end = end_utc.astimezone(self.tz)
        first_date = (local_start - timedelta(days=1)).date()
        last_date = (local_end + timedelta(days=1)).date()
        result: list[TimeWindow] = []
        for day in self.dates_between(first_date, last_date):
            window = self.window_for_date(day)
            if start_utc < window.end_utc and end_utc > window.start_utc:
                result.append(window)
        return result

    def shift_date_of_instant(self, instant: datetime) -> date:
        """Return the shift date owning ``instant`` under this schedule."""
        instant = as_utc(instant)
        local = instant.astimezone(self.tz)
        anchor_today = datetime.combine(
            local.date(), time(self.anchor_hour, self.anchor_minute), tzinfo=self.tz
        )
        if local < anchor_today:
            return local.date() - timedelta(days=1)
        return local.date()


def fallback_repeated_hour_utc(
    timezone_name: str, fall_back_date: date, hour: int = 1
) -> tuple[datetime, datetime]:
    """Return the two real UTC intervals behind a repeated fall-back wall hour.

    On a DST fall-back day the local wall hour ``hour:00-hour+1:00``
    occurs twice: once in daylight offset (before the transition) and
    once in standard offset (after it).  The returned tuple is
    ``(first_occurrence_start_utc, second_occurrence_start_utc)``; each
    occurrence is one hour long.  The two UTC instants are disjoint even
    though their displayed wall-clock ranges are identical.
    """
    tz = ZoneInfo(timezone_name)
    first_wall = datetime.combine(fall_back_date, time(hour, 0), tzinfo=tz)
    second_wall = datetime.combine(fall_back_date, time(hour, 0), tzinfo=tz)
    # Python's zoneinfo picks the pre-transition offset for fold=0 and
    # the post-transition offset for fold=1.
    first_wall = first_wall.replace(fold=0)
    second_wall = second_wall.replace(fold=1)
    first_utc = first_wall.astimezone(UTC)
    second_utc = second_wall.astimezone(UTC)
    if first_utc > second_utc:
        first_utc, second_utc = second_utc, first_utc
    return first_utc, second_utc
