"""Domain objects for the device daily coverage report.

The persistence layer (MongoDB or the in-memory test store) speaks plain
BSON-friendly documents; these dataclasses are the typed application
representation and provide ``to_doc``/``from_doc`` conversion.  All time
fields are normalized to timezone-aware UTC datetimes.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from .timegrid import UTC, as_utc, parse_instant, to_iso


def _dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return as_utc(value)
    return parse_instant(value)


def _rdt(value: Any) -> datetime:
    result = _dt(value)
    if result is None:
        raise ValueError(f"missing required datetime: {value!r}")
    return result


def _date(value: Any) -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    return date.fromisoformat(str(value)[:10])


@dataclass(frozen=True)
class DeviceConfig:
    """Per-device local timezone and shift anchor."""

    device_id: str
    timezone: str = "UTC"
    anchor_hour: int = 8
    anchor_minute: int = 0

    def to_doc(self) -> dict[str, Any]:
        return {
            "_id": self.device_id,
            "device_id": self.device_id,
            "timezone": self.timezone,
            "anchor_hour": self.anchor_hour,
            "anchor_minute": self.anchor_minute,
        }

    @classmethod
    def from_doc(cls, doc: dict[str, Any]) -> DeviceConfig:
        return cls(
            device_id=str(doc["device_id"] or doc["_id"]),
            timezone=doc.get("timezone", "UTC"),
            anchor_hour=int(doc.get("anchor_hour", 8)),
            anchor_minute=int(doc.get("anchor_minute", 0)),
        )


@dataclass(frozen=True)
class SegmentRecord:
    """One raw measurement interval sent by a device (an *original interval*)."""

    segment_id: str
    device_id: str
    start: datetime
    end: datetime
    source: str | None = None
    ingested_at: datetime | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "start", as_utc(self.start))
        object.__setattr__(self, "end", as_utc(self.end))
        if self.end <= self.start:
            raise ValueError(f"segment {self.segment_id} has non-positive duration")
        if self.ingested_at is not None:
            object.__setattr__(self, "ingested_at", as_utc(self.ingested_at))

    @property
    def interval(self):
        from .intervals import Interval

        return Interval(self.start, self.end)

    def to_doc(self) -> dict[str, Any]:
        return {
            "_id": self.segment_id,
            "segment_id": self.segment_id,
            "device_id": self.device_id,
            "start_utc": self.start,
            "end_utc": self.end,
            "source": self.source,
            "ingested_at": self.ingested_at,
            "meta": self.meta,
        }

    @classmethod
    def from_doc(cls, doc: dict[str, Any]) -> SegmentRecord:
        return cls(
            segment_id=str(doc.get("segment_id") or doc["_id"]),
            device_id=str(doc["device_id"]),
            start=_rdt(doc.get("start_utc") or doc.get("start")),
            end=_rdt(doc.get("end_utc") or doc.get("end")),
            source=doc.get("source"),
            ingested_at=_dt(doc.get("ingested_at")),
            meta=dict(doc.get("meta") or {}),
        )


@dataclass(frozen=True)
class DowntimeRecord:
    """An explicitly declared device downtime interval."""

    downtime_id: str
    device_id: str
    start: datetime
    end: datetime
    reason: str | None = None
    source: str | None = None
    ingested_at: datetime | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "start", as_utc(self.start))
        object.__setattr__(self, "end", as_utc(self.end))
        if self.end <= self.start:
            raise ValueError(f"downtime {self.downtime_id} has non-positive duration")
        if self.ingested_at is not None:
            object.__setattr__(self, "ingested_at", as_utc(self.ingested_at))

    @property
    def interval(self):
        from .intervals import Interval

        return Interval(self.start, self.end)

    def to_doc(self) -> dict[str, Any]:
        return {
            "_id": self.downtime_id,
            "downtime_id": self.downtime_id,
            "device_id": self.device_id,
            "start_utc": self.start,
            "end_utc": self.end,
            "reason": self.reason,
            "source": self.source,
            "ingested_at": self.ingested_at,
        }

    @classmethod
    def from_doc(cls, doc: dict[str, Any]) -> DowntimeRecord:
        return cls(
            downtime_id=str(doc.get("downtime_id") or doc["_id"]),
            device_id=str(doc["device_id"]),
            start=_rdt(doc.get("start_utc") or doc.get("start")),
            end=_rdt(doc.get("end_utc") or doc.get("end")),
            reason=doc.get("reason"),
            source=doc.get("source"),
            ingested_at=_dt(doc.get("ingested_at")),
        )


@dataclass(frozen=True)
class CorrectionOperation:
    """One directive inside a signed correction/supplement document.

    Supported operations:
    - ``add_observations``: add corrected measurement intervals.
    - ``add_downtime``: add explicitly declared downtime intervals.
    - ``void_segments``: invalidate raw segments by id.
    - ``void_observation_intervals``: remove observation ranges.
    - ``void_downtime_intervals``: remove downtime ranges.
    """

    op: str
    intervals: list[tuple[datetime, datetime]] = field(default_factory=list)
    segment_ids: list[str] = field(default_factory=list)
    note: str | None = None

    VALID_OPS = (
        "add_observations",
        "add_downtime",
        "void_segments",
        "void_observation_intervals",
        "void_downtime_intervals",
    )

    def __post_init__(self) -> None:
        if self.op not in self.VALID_OPS:
            raise ValueError(f"unknown correction op {self.op!r}")
        normalized = [(as_utc(s), as_utc(e)) for s, e in self.intervals]
        object.__setattr__(self, "intervals", normalized)

    def to_doc(self) -> dict[str, Any]:
        return {
            "op": self.op,
            "intervals": [
                {"start_utc": to_iso(s), "end_utc": to_iso(e)} for s, e in self.intervals
            ],
            "segment_ids": list(self.segment_ids),
            "note": self.note,
        }

    @classmethod
    def from_doc(cls, doc: dict[str, Any]) -> CorrectionOperation:
        intervals: list[tuple[datetime, datetime]] = []
        for item in doc.get("intervals") or []:
            if isinstance(item, dict):
                intervals.append(
                    (
                        _rdt(item.get("start_utc") or item.get("start")),
                        _rdt(item.get("end_utc") or item.get("end")),
                    )
                )
            else:
                start, end = item
                intervals.append((_rdt(start), _rdt(end)))
        return cls(
            op=str(doc["op"]),
            intervals=intervals,
            segment_ids=[str(x) for x in (doc.get("segment_ids") or [])],
            note=doc.get("note"),
        )


@dataclass(frozen=True)
class CorrectionDocument:
    """A signed correction or late supplement.

    Ordering for conflict resolution is ``(authority_at, authority_seq)``
    -- the authoritative signing/issue time carried by the document --
    never ``ingested_at`` (arrival order).  A late-arriving document with
    an older authority therefore cannot override a newer signed
    correction; operations are applied oldest-first so newer directives
    win.

    ``covers`` lists the explicit ``(device_id, shift_date)`` day accounts
    touched by a cross-day revision (a two-day correction lists both).
    """

    correction_id: str
    authority_at: datetime
    operations: list[CorrectionOperation]
    device_ids: list[str] = field(default_factory=list)
    covers: list[tuple[str, date]] = field(default_factory=list)
    authority_seq: int = 0
    revision_id: str | None = None
    signer: str | None = None
    ingested_at: datetime | None = None
    title: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "authority_at", as_utc(self.authority_at))
        if self.ingested_at is not None:
            object.__setattr__(self, "ingested_at", as_utc(self.ingested_at))
        normalized_covers = [(str(device_id), _date(day)) for device_id, day in self.covers]
        object.__setattr__(self, "covers", normalized_covers)

    @property
    def authority_key(self) -> tuple[datetime, int, str]:
        return (self.authority_at, self.authority_seq, self.correction_id)

    def covers_key_set(self) -> set[tuple[str, str]]:
        return {(device_id, day.isoformat()) for device_id, day in self.covers}

    def to_doc(self) -> dict[str, Any]:
        return {
            "_id": self.correction_id,
            "correction_id": self.correction_id,
            "authority_at": self.authority_at,
            "authority_seq": self.authority_seq,
            "revision_id": self.revision_id,
            "signer": self.signer,
            "ingested_at": self.ingested_at,
            "title": self.title,
            "device_ids": list(self.device_ids),
            "covers": [
                {"device_id": device_id, "shift_date": day.isoformat()}
                for device_id, day in self.covers
            ],
            "operations": [op.to_doc() for op in self.operations],
        }

    @classmethod
    def from_doc(cls, doc: dict[str, Any]) -> CorrectionDocument:
        covers = [
            (str(item["device_id"]), _date(item["shift_date"]))
            for item in (doc.get("covers") or [])
        ]
        if not covers:
            covers = [
                (str(d), _date(doc.get("shift_date", "1970-01-01")))
                for d in doc.get("device_ids") or []
            ]
        return cls(
            correction_id=str(doc.get("correction_id") or doc["_id"]),
            authority_at=_dt(doc["authority_at"]) or datetime.now(tz=UTC),
            operations=[CorrectionOperation.from_doc(op) for op in doc.get("operations") or []],
            device_ids=[str(d) for d in doc.get("device_ids") or []],
            covers=covers,
            authority_seq=int(doc.get("authority_seq", 0)),
            revision_id=doc.get("revision_id"),
            signer=doc.get("signer"),
            ingested_at=_dt(doc.get("ingested_at")),
            title=doc.get("title"),
        )


@dataclass(frozen=True)
class DayAccount:
    """One device x local-shift-date daily account (a report grid cell)."""

    device_id: str
    shift_date: str
    timezone: str
    anchor_hour: int
    anchor_minute: int
    window_start_utc: datetime
    window_end_utc: datetime
    window_ms: int
    covered_ms: int
    explicit_downtime_ms: int
    unobserved_ms: int
    raw_observation_ms: int
    duplicated_ms: int
    observation_segment_count: int
    effective_observation_count: int
    covered_intervals: list[dict[str, str]] = field(default_factory=list)
    downtime_intervals: list[dict[str, str]] = field(default_factory=list)
    unobserved_intervals: list[dict[str, str]] = field(default_factory=list)
    basis_fingerprint: str | None = None

    @property
    def key(self) -> tuple[str, str]:
        return (self.device_id, self.shift_date)

    @property
    def covered_seconds(self) -> float:
        return self.covered_ms / 1000.0

    @property
    def explicit_downtime_seconds(self) -> float:
        return self.explicit_downtime_ms / 1000.0

    @property
    def unobserved_seconds(self) -> float:
        return self.unobserved_ms / 1000.0

    def to_cell_dict(self) -> dict[str, Any]:
        """Stable, JSON/Bson-friendly cell representation used for equality."""
        return {
            "device_id": self.device_id,
            "shift_date": self.shift_date,
            "timezone": self.timezone,
            "anchor_hour": self.anchor_hour,
            "anchor_minute": self.anchor_minute,
            "window_start_utc": to_iso(self.window_start_utc),
            "window_end_utc": to_iso(self.window_end_utc),
            "window_ms": self.window_ms,
            "covered_ms": self.covered_ms,
            "explicit_downtime_ms": self.explicit_downtime_ms,
            "unobserved_ms": self.unobserved_ms,
            "raw_observation_ms": self.raw_observation_ms,
            "duplicated_ms": self.duplicated_ms,
            "observation_segment_count": self.observation_segment_count,
            "effective_observation_count": self.effective_observation_count,
            "covered_intervals": list(self.covered_intervals),
            "downtime_intervals": list(self.downtime_intervals),
            "unobserved_intervals": list(self.unobserved_intervals),
            "basis_fingerprint": self.basis_fingerprint,
        }

    def to_doc(self) -> dict[str, Any]:
        doc = self.to_cell_dict()
        doc["window_start_utc"] = self.window_start_utc
        doc["window_end_utc"] = self.window_end_utc
        return doc

    @classmethod
    def from_doc(cls, doc: dict[str, Any]) -> DayAccount:
        return cls(
            device_id=str(doc["device_id"]),
            shift_date=str(doc["shift_date"]),
            timezone=str(doc.get("timezone", "UTC")),
            anchor_hour=int(doc.get("anchor_hour", 8)),
            anchor_minute=int(doc.get("anchor_minute", 0)),
            window_start_utc=_rdt(doc["window_start_utc"]),
            window_end_utc=_rdt(doc["window_end_utc"]),
            window_ms=int(doc["window_ms"]),
            covered_ms=int(doc["covered_ms"]),
            explicit_downtime_ms=int(doc["explicit_downtime_ms"]),
            unobserved_ms=int(doc["unobserved_ms"]),
            raw_observation_ms=int(doc.get("raw_observation_ms", 0)),
            duplicated_ms=int(doc.get("duplicated_ms", 0)),
            observation_segment_count=int(doc.get("observation_segment_count", 0)),
            effective_observation_count=int(doc.get("effective_observation_count", 0)),
            covered_intervals=list(doc.get("covered_intervals") or []),
            downtime_intervals=list(doc.get("downtime_intervals") or []),
            unobserved_intervals=list(doc.get("unobserved_intervals") or []),
            basis_fingerprint=doc.get("basis_fingerprint"),
        )


def fingerprint_documents(docs: Iterable[Any]) -> str:
    """Deterministic content fingerprint of the source state for a cell."""
    h = hashlib.sha256()
    for doc in sorted(docs, key=lambda item: str(item)):
        h.update(str(doc).encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()[:16]


@dataclass(frozen=True)
class ReportVersion:
    """An immutable, signed report version (one published grid snapshot).

     A cross-day revision stores both (or all) affected day accounts in
     the same document and is made visible by a single atomic head
     pointer flip, so readers can never observe two days from different
    签发 versions.  Any version can be reopened independently via
     :meth:`DailyReportService.reopen_version`.
    """

    version_id: str
    version_seq: int
    signed_at: datetime
    accounts: list[DayAccount]
    signer: str | None = None
    revision_id: str | None = None
    parent_version_id: str | None = None
    status: str = "signed"
    basis_max_authority_at: datetime | None = None
    basis_fingerprint: str | None = None
    note: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "signed_at", as_utc(self.signed_at))
        if self.basis_max_authority_at is not None:
            object.__setattr__(self, "basis_max_authority_at", as_utc(self.basis_max_authority_at))

    @property
    def grid_keys(self) -> list[tuple[str, str]]:
        return [account.key for account in self.accounts]

    def account(self, device_id: str, shift_date: str) -> DayAccount | None:
        for account in self.accounts:
            if account.device_id == device_id and account.shift_date == shift_date:
                return account
        return None

    def to_doc(self) -> dict[str, Any]:
        return {
            "_id": self.version_id,
            "version_id": self.version_id,
            "version_seq": self.version_seq,
            "signed_at": self.signed_at,
            "signer": self.signer,
            "revision_id": self.revision_id,
            "parent_version_id": self.parent_version_id,
            "status": self.status,
            "basis_max_authority_at": self.basis_max_authority_at,
            "basis_fingerprint": self.basis_fingerprint,
            "note": self.note,
            "accounts": [account.to_doc() for account in self.accounts],
        }

    @classmethod
    def from_doc(cls, doc: dict[str, Any]) -> ReportVersion:
        return cls(
            version_id=str(doc.get("version_id") or doc["_id"]),
            version_seq=int(doc.get("version_seq", 0)),
            signed_at=_dt(doc.get("signed_at")) or datetime.now(tz=UTC),
            accounts=[DayAccount.from_doc(item) for item in doc.get("accounts") or []],
            signer=doc.get("signer"),
            revision_id=doc.get("revision_id"),
            parent_version_id=doc.get("parent_version_id"),
            status=str(doc.get("status", "signed")),
            basis_max_authority_at=_dt(doc.get("basis_max_authority_at")),
            basis_fingerprint=doc.get("basis_fingerprint"),
            note=doc.get("note"),
        )


@dataclass
class ReportDraft:
    """A mutable working grid reopened from a signed version or a fresh calc."""

    draft_id: str
    created_at: datetime
    cells: dict[tuple[str, str], DayAccount]
    base_version_id: str | None = None
    revision_id: str | None = None
    note: str | None = None

    def to_doc(self) -> dict[str, Any]:
        return {
            "_id": self.draft_id,
            "draft_id": self.draft_id,
            "created_at": self.created_at,
            "base_version_id": self.base_version_id,
            "revision_id": self.revision_id,
            "note": self.note,
            "cells": [cell.to_doc() for cell in self.cells.values()],
        }

    @classmethod
    def from_doc(cls, doc: dict[str, Any]) -> ReportDraft:
        cells = {
            (cell.device_id, cell.shift_date): cell
            for cell in (DayAccount.from_doc(item) for item in doc.get("cells") or [])
        }
        return cls(
            draft_id=str(doc.get("draft_id") or doc["_id"]),
            created_at=_dt(doc.get("created_at")) or datetime.now(tz=UTC),
            cells=cells,
            base_version_id=doc.get("base_version_id"),
            revision_id=doc.get("revision_id"),
            note=doc.get("note"),
        )


@dataclass(frozen=True)
class RecomputeStats:
    """Query-volume accounting for full vs incremental recomputation."""

    mode: str
    segment_docs_fetched: int
    full_batch_segment_docs: int
    affected_keys: list[tuple[str, str]]
    reused_keys: list[tuple[str, str]]
    per_key_fetched: dict[str, int]
    query_count: int

    @property
    def recheck_ratio(self) -> float:
        if self.full_batch_segment_docs == 0:
            return 0.0
        return self.segment_docs_fetched / self.full_batch_segment_docs

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "segment_docs_fetched": self.segment_docs_fetched,
            "full_batch_segment_docs": self.full_batch_segment_docs,
            "recheck_ratio": self.recheck_ratio,
            "affected_keys": [f"{d}@{dt}" for d, dt in self.affected_keys],
            "reused_keys": [f"{d}@{dt}" for d, dt in self.reused_keys],
            "per_key_fetched": self.per_key_fetched,
            "query_count": self.query_count,
        }


def grids_cell_equal(
    left: dict[tuple[str, str], DayAccount] | ReportVersion,
    right: dict[tuple[str, str], DayAccount] | ReportVersion,
) -> tuple[bool, list[str]]:
    """Compare two report grids cell-by-cell on stable cell dictionaries.

    Version metadata (version id, signing time) is intentionally ignored;
    every metric and interval list must match exactly.
    """
    left_cells = left.accounts if isinstance(left, ReportVersion) else list(left.values())
    right_cells = right.accounts if isinstance(right, ReportVersion) else list(right.values())
    left_map = {cell.key: cell.to_cell_dict() for cell in left_cells}
    right_map = {cell.key: cell.to_cell_dict() for cell in right_cells}
    differences: list[str] = []
    if set(left_map) != set(right_map):
        only_left = sorted(set(left_map) - set(right_map))
        only_right = sorted(set(right_map) - set(left_map))
        differences.append(f"key-set mismatch only_left={only_left} only_right={only_right}")
    for key in sorted(set(left_map) & set(right_map)):
        if left_map[key] != right_map[key]:
            differences.append(f"cell mismatch at {key}")
    return (not differences, differences)
