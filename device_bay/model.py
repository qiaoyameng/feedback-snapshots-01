"""Gantry record model with precision- and offset-faithful DICOM handling."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydicom.valuerep import DT


class Precision(Enum):
    """Number of DICOM DT date/time components present in a raw value."""

    YEAR = 4
    MONTH = 6
    DAY = 8
    HOUR = 10
    MINUTE = 12
    SECOND = 14

    @classmethod
    def for_digits(cls, digits: int) -> "Precision":
        try:
            return cls(digits)
        except ValueError:
            raise ValueError(
                f"Unsupported component count {digits}; expected one of "
                "4, 6, 8, 10, 12 or 14"
            ) from None


_RE_RAW = re.compile(
    r"^(?P<components>\d{4}(?:\d{2}){0,5})"
    r"(?:\.(?P<fraction>\d{1,6}))?"
    r"(?P<offset>[+-]\d{4})?$"
)


@dataclass
class Correction:
    """A late-arriving correction applied to a record."""

    previous_raw: str
    new_raw: str
    corrected_at: datetime
    note: str = ""


@dataclass
class GantryRecord:
    """A single gantry record from the device bay.

    The raw DICOM value is kept verbatim so that converting the record
    back to DICOM preserves the original precision and offset state.
    """

    record_id: str
    vendor: str
    raw: str
    declared_local_month: Optional[str] = None
    region: Optional[str] = None
    corrections: list[Correction] = field(default_factory=list)

    def __post_init__(self) -> None:
        parsed = _parse_raw(self.raw)
        self._precision = parsed[0]
        self._offset = parsed[1]
        self._local_floor = parsed[2]
        self._local_ceil = parsed[3]
        if self.declared_local_month is not None:
            self.declared_local_month = _normalize_month(self.declared_local_month)

    # -- raw value handling -------------------------------------------------

    @property
    def precision(self) -> Precision:
        """Precision of the raw DICOM value."""
        return self._precision

    @property
    def has_offset(self) -> bool:
        """Whether the raw value carries a UTC offset suffix."""
        return self._offset is not None

    @property
    def offset(self) -> Optional[timezone]:
        """UTC offset stated by the raw value, if any."""
        return self._offset

    @property
    def is_precise(self) -> bool:
        """Whether the raw value is precise to the second (or finer)."""
        return self._precision is Precision.SECOND

    @property
    def dt(self) -> DT:
        """The raw value as a :class:`pydicom.valuerep.DT` object."""
        return DT(self.raw)

    def to_dicom(self) -> str:
        """Convert back to DICOM, keeping the same precision/offset state."""
        return str(self.dt)

    # -- corrections ----------------------------------------------------------

    @property
    def original_raw(self) -> str:
        """The raw value as first received, before any correction."""
        if self.corrections:
            return self.corrections[0].previous_raw
        return self.raw

    def apply_correction(
        self, new_raw: str, corrected_at: datetime, note: str = ""
    ) -> None:
        """Apply a late-arriving correction, keeping the prior value."""
        correction = Correction(
            previous_raw=self.raw,
            new_raw=new_raw,
            corrected_at=corrected_at,
            note=note,
        )
        _parse_raw(new_raw)  # validate before mutating
        self.corrections.append(correction)
        self.raw = new_raw
        self.__post_init__()

    # -- time semantics -------------------------------------------------------

    def tzinfo_for(self, region: Optional[str] = None) -> Optional[ZoneInfo]:
        """Resolve a usable timezone from a region record, if any."""
        name = region or self.region
        if not name:
            return None
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError, KeyError):
            return None

    def utc_interval(
        self, region: Optional[str] = None
    ) -> Optional[tuple[datetime, datetime]]:
        """Possible UTC interval ``[start, end)`` covered by the raw value.

        Returns ``None`` when the value has no offset and no usable region
        record exists, i.e. the evidence is insufficient to locate it in
        UTC at all.
        """
        if self._offset is not None:
            delta = self._offset.utcoffset(None)
            assert delta is not None
            return (
                (self._local_floor - delta).replace(tzinfo=timezone.utc),
                (self._local_ceil - delta).replace(tzinfo=timezone.utc),
            )

        tzinfo = self.tzinfo_for(region)
        if tzinfo is None:
            return None

        # Widen the interval to cover any offset change (e.g. DST)
        # inside the covered local span.
        start_offset = tzinfo.utcoffset(self._local_floor)
        end_offset = tzinfo.utcoffset(self._local_ceil - timedelta(microseconds=1))
        offsets = [o for o in (start_offset, end_offset) if o is not None]
        if not offsets:
            return None
        return (
            (self._local_floor - max(offsets)).replace(tzinfo=timezone.utc),
            (self._local_ceil - min(offsets)).replace(tzinfo=timezone.utc),
        )


def _normalize_month(value: str) -> str:
    """Normalize a declared local month to ``YYYYMM``."""
    digits = value.replace("-", "")
    if not re.fullmatch(r"\d{6}", digits):
        raise ValueError(f"Invalid declared local month: {value!r}")
    month = int(digits[4:6])
    if not 1 <= month <= 12:
        raise ValueError(f"Invalid declared local month: {value!r}")
    return digits


def _parse_raw(
    raw: str,
) -> tuple[Precision, Optional[timezone], datetime, datetime]:
    """Parse a raw DICOM DA/DT value.

    Returns the precision, the UTC offset (if present), and the local
    ``[floor, ceil)`` span covered by the stated components.
    """
    match = _RE_RAW.match(raw.strip())
    if not match:
        raise ValueError(f"Non-conformant DICOM DA/DT value: {raw!r}")

    components = match.group("components")
    precision = Precision.for_digits(len(components))
    if match.group("fraction") and precision is not Precision.SECOND:
        raise ValueError(
            f"Fractional seconds require second precision: {raw!r}"
        )

    # Validate calendar components through pydicom's DT parser.
    dt_value = DT(raw)
    if dt_value is None:
        raise ValueError(f"Empty DICOM DA/DT value: {raw!r}")

    offset = dt_value.tzinfo if isinstance(dt_value.tzinfo, timezone) else None

    floor = datetime(
        dt_value.year,
        dt_value.month,
        dt_value.day,
        dt_value.hour,
        dt_value.minute,
        dt_value.second,
        dt_value.microsecond,
    )
    ceil = _raise_precision(floor, precision)
    return precision, offset, floor, ceil


def _raise_precision(value: datetime, precision: Precision) -> datetime:
    """Exclusive upper bound of the span covered by ``precision``."""
    if precision is Precision.YEAR:
        return value.replace(year=value.year + 1)
    if precision is Precision.MONTH:
        if value.month == 12:
            return value.replace(year=value.year + 1, month=1)
        return value.replace(month=value.month + 1)
    if precision is Precision.DAY:
        return value + timedelta(days=1)
    if precision is Precision.HOUR:
        return value + timedelta(hours=1)
    if precision is Precision.MINUTE:
        return value + timedelta(minutes=1)
    return value + timedelta(seconds=1)
