"""Device bay registry: UTC-month queries, reports and corrections."""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from device_bay.model import GantryRecord, _normalize_month


@dataclass
class ConfirmedEntry:
    """A record with a comparable precise UTC instant."""

    record_id: str
    utc_instant: datetime
    raw: str


@dataclass
class BoundaryEntry:
    """A record that may straddle the queried month's boundary."""

    record_id: str
    possible_start: datetime
    possible_end: datetime
    raw: str


@dataclass
class InsufficientEntry:
    """A record lacking the evidence needed for UTC placement."""

    record_id: str
    raw: str
    reason: str


@dataclass
class MonthlyReport:
    """Result of querying the bay by UTC month."""

    year: int
    month: int
    generated_at: datetime
    confirmed: list[ConfirmedEntry] = field(default_factory=list)
    boundary: list[BoundaryEntry] = field(default_factory=list)
    insufficient: list[InsufficientEntry] = field(default_factory=list)

    def summary(self) -> str:
        return (
            f"UTC {self.year:04}-{self.month:02}: "
            f"{len(self.confirmed)} confirmed, "
            f"{len(self.boundary)} boundary, "
            f"{len(self.insufficient)} insufficient-evidence"
        )


@dataclass
class LocalMonthEntry:
    """A record reviewed by its sender-declared local month."""

    record_id: str
    vendor: str
    raw: str
    original_raw: str
    declared_local_month: str


class DeviceBay:
    """Registry of gantry records from the device bay."""

    def __init__(self) -> None:
        self._records: dict[str, GantryRecord] = {}
        self._region_records: dict[str, str] = {}
        self._published: dict[tuple[int, int], MonthlyReport] = {}

    # -- intake ---------------------------------------------------------------

    def register_region(self, vendor: str, region: str) -> None:
        """Record the usable region (IANA timezone) for a vendor."""
        self._region_records[vendor] = region

    def region_for(self, record: GantryRecord) -> Optional[str]:
        """Usable region record for a record: its own, else its vendor's."""
        return record.region or self._region_records.get(record.vendor)

    def add_record(self, record: GantryRecord) -> None:
        if record.record_id in self._records:
            raise ValueError(f"Duplicate record id: {record.record_id!r}")
        self._records[record.record_id] = record

    def get(self, record_id: str) -> GantryRecord:
        return self._records[record_id]

    # -- corrections ------------------------------------------------------------

    def apply_correction(
        self,
        record_id: str,
        new_raw: str,
        corrected_at: Optional[datetime] = None,
        note: str = "",
    ) -> None:
        """Apply a late-arriving correction to a record.

        The record's prior value stays available via
        :attr:`GantryRecord.original_raw`, and any monthly report
        published before the correction remains untouched.
        """
        record = self._records[record_id]
        record.apply_correction(
            new_raw, corrected_at or datetime.now(timezone.utc), note
        )

    # -- queries ----------------------------------------------------------------

    def query_utc_month(
        self,
        year: int,
        month: int,
        now: Optional[datetime] = None,
    ) -> MonthlyReport:
        """Classify records for a UTC month.

        * Records with a comparable precise instant (second precision and
          a known offset, either their own or derived from a usable region
          record) go into the confirmed list, ordered by UTC time.
        * Less precise records whose possible UTC span may straddle the
          queried month's boundary are listed separately.
        * Records with no offset and no usable region record are marked
          as insufficient evidence.
        """
        month_start = datetime(year, month, 1, tzinfo=timezone.utc)
        if month == 12:
            month_end = month_start.replace(year=year + 1, month=1)
        else:
            month_end = month_start.replace(month=month + 1)

        report = MonthlyReport(
            year=year,
            month=month,
            generated_at=now or datetime.now(timezone.utc),
        )
        for record in self._records.values():
            interval = record.utc_interval(self.region_for(record))
            if interval is None:
                report.insufficient.append(
                    InsufficientEntry(
                        record_id=record.record_id,
                        raw=record.raw,
                        reason="no UTC offset and no usable region record",
                    )
                )
                continue

            start, end = interval
            if end <= month_start or start >= month_end:
                continue  # cannot fall in the queried month

            if record.is_precise:
                report.confirmed.append(
                    ConfirmedEntry(
                        record_id=record.record_id,
                        utc_instant=start,
                        raw=record.raw,
                    )
                )
            else:
                report.boundary.append(
                    BoundaryEntry(
                        record_id=record.record_id,
                        possible_start=start,
                        possible_end=end,
                        raw=record.raw,
                    )
                )

        report.confirmed.sort(key=lambda entry: entry.utc_instant)
        report.boundary.sort(key=lambda entry: entry.possible_start)
        report.insufficient.sort(key=lambda entry: entry.record_id)
        return report

    def query_local_month(self, declared_month: str) -> list[LocalMonthEntry]:
        """Re-check originals by the sender-declared local month."""
        wanted = _normalize_month(declared_month)
        entries = [
            LocalMonthEntry(
                record_id=record.record_id,
                vendor=record.vendor,
                raw=record.raw,
                original_raw=record.original_raw,
                declared_local_month=record.declared_local_month or "",
            )
            for record in self._records.values()
            if record.declared_local_month == wanted
        ]
        entries.sort(key=lambda entry: entry.record_id)
        return entries

    # -- published reports ------------------------------------------------------

    def publish_monthly_report(
        self,
        year: int,
        month: int,
        now: Optional[datetime] = None,
    ) -> MonthlyReport:
        """Publish an immutable snapshot of the current monthly query."""
        report = copy.deepcopy(self.query_utc_month(year, month, now))
        self._published[(year, month)] = report
        return report

    def published_report(self, year: int, month: int) -> MonthlyReport:
        """Reopen a previously published monthly report as it was."""
        try:
            return copy.deepcopy(self._published[(year, month)])
        except KeyError:
            raise KeyError(
                f"No published report for UTC {year:04}-{month:02}"
            ) from None
