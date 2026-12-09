"""Storage abstraction and the in-memory implementation used by tests/bench.

:class:`MemoryStore` mirrors the MongoDB query predicates used by
:class:`~daily_report.mongo_store.MongoStore` (half-open interval overlap
``start < window_end AND end > window_start``) and the atomic version/head
publication protocol.  It is thread-safe so the concurrency acceptance
scenario can run without a live MongoDB server.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from .model import (
    CorrectionDocument,
    DeviceConfig,
    DowntimeRecord,
    ReportDraft,
    ReportVersion,
    SegmentRecord,
)
from .timegrid import as_utc


@dataclass
class QueryLogEntry:
    collection: str
    predicate: dict[str, Any]
    returned: int


class Store(Protocol):
    def upsert_device_config(self, config: DeviceConfig) -> None: ...
    def get_device_config(self, device_id: str) -> DeviceConfig | None: ...
    def list_device_configs(self) -> list[DeviceConfig]: ...

    def insert_segment(self, segment: SegmentRecord) -> None: ...
    def insert_segments(self, segments: list[SegmentRecord]) -> int: ...
    def all_segments(self, device_id: str | None = None) -> list[SegmentRecord]: ...
    def segments_overlapping(
        self, device_id: str, start_utc: datetime, end_utc: datetime
    ) -> list[SegmentRecord]: ...
    def count_segments(self, device_id: str | None = None) -> int: ...

    def insert_downtime(self, record: DowntimeRecord) -> None: ...
    def insert_downtimes(self, records: list[DowntimeRecord]) -> int: ...
    def all_downtime(self, device_id: str | None = None) -> list[DowntimeRecord]: ...
    def downtime_overlapping(
        self, device_id: str, start_utc: datetime, end_utc: datetime
    ) -> list[DowntimeRecord]: ...

    def insert_correction(self, correction: CorrectionDocument) -> None: ...
    def all_corrections(self, device_id: str | None = None) -> list[CorrectionDocument]: ...
    def corrections_for_day(self, device_id: str, shift_date: str) -> list[CorrectionDocument]: ...

    def insert_version(self, version: ReportVersion) -> None: ...
    def get_version(self, version_id: str) -> ReportVersion | None: ...
    def list_versions(self) -> list[ReportVersion]: ...
    def get_head_version_id(self) -> str | None: ...
    def publish_head(self, version_id: str, revision_id: str | None = None) -> None: ...
    def cas_head(
        self,
        expected_version_id: str | None,
        new_version_id: str,
        revision_id: str | None = None,
    ) -> bool: ...
    def get_current_version(self) -> ReportVersion | None: ...

    def save_draft(self, draft: ReportDraft) -> None: ...
    def get_draft(self, draft_id: str) -> ReportDraft | None: ...

    query_log: list[QueryLogEntry]


def _overlaps(
    record_start: datetime, record_end: datetime, win_start: datetime, win_end: datetime
) -> bool:
    return as_utc(record_start) < as_utc(win_end) and as_utc(record_end) > as_utc(win_start)


class MemoryStore:
    """Thread-safe in-process store with MongoDB-equivalent interval queries."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._devices: dict[str, DeviceConfig] = {}
        self._segments: dict[str, SegmentRecord] = {}
        self._segments_by_device: dict[str, dict[str, SegmentRecord]] = {}
        self._downtime: dict[str, DowntimeRecord] = {}
        self._downtime_by_device: dict[str, dict[str, DowntimeRecord]] = {}
        self._corrections: dict[str, CorrectionDocument] = {}
        self._versions: dict[str, ReportVersion] = {}
        self._drafts: dict[str, ReportDraft] = {}
        self._head_version_id: str | None = None
        self._head_revision_id: str | None = None
        self.query_log: list[QueryLogEntry] = []
        # Test hook: invoked (outside the lock) after a head flip.
        self.on_publish_head: Any = None

    # ---- devices -------------------------------------------------------
    def upsert_device_config(self, config: DeviceConfig) -> None:
        with self._lock:
            self._devices[config.device_id] = config

    def get_device_config(self, device_id: str) -> DeviceConfig | None:
        with self._lock:
            return self._devices.get(device_id)

    def list_device_configs(self) -> list[DeviceConfig]:
        with self._lock:
            return [self._devices[key] for key in sorted(self._devices)]

    # ---- segments ------------------------------------------------------
    def insert_segment(self, segment: SegmentRecord) -> None:
        with self._lock:
            self._segments[segment.segment_id] = segment
            self._segments_by_device.setdefault(segment.device_id, {})[segment.segment_id] = segment

    def insert_segments(self, segments: list[SegmentRecord]) -> int:
        with self._lock:
            for segment in segments:
                self._segments[segment.segment_id] = segment
                self._segments_by_device.setdefault(segment.device_id, {})[segment.segment_id] = (
                    segment
                )
            return len(segments)

    def all_segments(self, device_id: str | None = None) -> list[SegmentRecord]:
        with self._lock:
            if device_id is not None:
                result = list(self._segments_by_device.get(device_id, {}).values())
            else:
                result = list(self._segments.values())
        result.sort(key=lambda s: (s.device_id, s.start, s.segment_id))
        self.query_log.append(
            QueryLogEntry(
                "measurement_segments", {"device_id": device_id, "scope": "all"}, len(result)
            )
        )
        return result

    def segments_overlapping(
        self, device_id: str, start_utc: datetime, end_utc: datetime
    ) -> list[SegmentRecord]:
        start_utc, end_utc = as_utc(start_utc), as_utc(end_utc)
        with self._lock:
            bucket = self._segments_by_device.get(device_id, {})
            result = [
                seg for seg in bucket.values() if _overlaps(seg.start, seg.end, start_utc, end_utc)
            ]
        result.sort(key=lambda s: (s.start, s.segment_id))
        self.query_log.append(
            QueryLogEntry(
                "measurement_segments",
                {
                    "device_id": device_id,
                    "start_utc": start_utc.isoformat(),
                    "end_utc": end_utc.isoformat(),
                    "op": "overlap",
                },
                len(result),
            )
        )
        return result

    def count_segments(self, device_id: str | None = None) -> int:
        with self._lock:
            if device_id is None:
                return len(self._segments)
            return len(self._segments_by_device.get(device_id, {}))

    # ---- downtime ------------------------------------------------------
    def insert_downtime(self, record: DowntimeRecord) -> None:
        with self._lock:
            self._downtime[record.downtime_id] = record
            self._downtime_by_device.setdefault(record.device_id, {})[record.downtime_id] = record

    def insert_downtimes(self, records: list[DowntimeRecord]) -> int:
        with self._lock:
            for record in records:
                self._downtime[record.downtime_id] = record
                self._downtime_by_device.setdefault(record.device_id, {})[record.downtime_id] = (
                    record
                )
            return len(records)

    def all_downtime(self, device_id: str | None = None) -> list[DowntimeRecord]:
        with self._lock:
            if device_id is not None:
                result = list(self._downtime_by_device.get(device_id, {}).values())
            else:
                result = list(self._downtime.values())
        result.sort(key=lambda r: (r.device_id, r.start, r.downtime_id))
        return result

    def downtime_overlapping(
        self, device_id: str, start_utc: datetime, end_utc: datetime
    ) -> list[DowntimeRecord]:
        start_utc, end_utc = as_utc(start_utc), as_utc(end_utc)
        with self._lock:
            bucket = self._downtime_by_device.get(device_id, {})
            result = [
                rec for rec in bucket.values() if _overlaps(rec.start, rec.end, start_utc, end_utc)
            ]
        result.sort(key=lambda r: (r.start, r.downtime_id))
        return result

    # ---- corrections ---------------------------------------------------
    def insert_correction(self, correction: CorrectionDocument) -> None:
        with self._lock:
            self._corrections[correction.correction_id] = correction

    def all_corrections(self, device_id: str | None = None) -> list[CorrectionDocument]:
        with self._lock:
            result = list(self._corrections.values())
        if device_id is not None:
            result = [
                c
                for c in result
                if device_id in c.device_ids or any(d == device_id for d, _ in c.covers)
            ]
        result.sort(key=lambda c: c.authority_key)
        return result

    def corrections_for_day(self, device_id: str, shift_date: str) -> list[CorrectionDocument]:
        with self._lock:
            result = [
                c
                for c in self._corrections.values()
                if (device_id, shift_date) in c.covers_key_set()
                or (device_id in c.device_ids and not c.covers)
            ]
        result.sort(key=lambda c: c.authority_key)
        return result

    # ---- versions / atomic head ---------------------------------------
    def insert_version(self, version: ReportVersion) -> None:
        with self._lock:
            if version.version_id in self._versions:
                raise ValueError(f"version {version.version_id} already exists (immutable)")
            self._versions[version.version_id] = version

    def get_version(self, version_id: str) -> ReportVersion | None:
        with self._lock:
            return self._versions.get(version_id)

    def list_versions(self) -> list[ReportVersion]:
        with self._lock:
            return [
                self._versions[k]
                for k in sorted(self._versions, key=lambda vid: self._versions[vid].version_seq)
            ]

    def get_head_version_id(self) -> str | None:
        with self._lock:
            return self._head_version_id

    def publish_head(self, version_id: str, revision_id: str | None = None) -> None:
        with self._lock:
            if version_id not in self._versions:
                raise KeyError(f"cannot publish unknown version {version_id}")
            self._head_version_id = version_id
            self._head_revision_id = revision_id
            hook = self.on_publish_head
        if hook is not None:
            hook(version_id)

    def cas_head(
        self,
        expected_version_id: str | None,
        new_version_id: str,
        revision_id: str | None = None,
    ) -> bool:
        with self._lock:
            if self._head_version_id != expected_version_id:
                return False
            if new_version_id not in self._versions:
                raise KeyError(f"cannot publish unknown version {new_version_id}")
            self._head_version_id = new_version_id
            self._head_revision_id = revision_id
            return True

    def get_current_version(self) -> ReportVersion | None:
        with self._lock:
            if self._head_version_id is None:
                return None
            return self._versions.get(self._head_version_id)

    # ---- drafts --------------------------------------------------------
    def save_draft(self, draft: ReportDraft) -> None:
        with self._lock:
            self._drafts[draft.draft_id] = draft

    def get_draft(self, draft_id: str) -> ReportDraft | None:
        with self._lock:
            return self._drafts.get(draft_id)

    def reset_metrics(self) -> None:
        self.query_log.clear()
