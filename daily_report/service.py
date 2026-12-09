"""High-level DailyReportService tying time grid, algebra, resolution and store.

Typical flow::

    service = DailyReportService(MemoryStore())
    service.register_device("dev-1", timezone="America/New_York")
    service.add_segments([...])
    grid = service.recompute_full()
    version = service.sign_grid(grid.cells, signer="operator")
    # ... later: one small segment arrives ...
    result = service.recompute_incremental_for_segment(new_segment, base=version)
    assert grids_cell_equal(result.cells, service.recompute_full().cells)[0]
    new_version = service.sign_grid(result.cells, signer="operator", revision_id="rev-2")
    reopened = service.reopen_version(version.version_id)  # independent draft

The service never mutates signed :class:`ReportVersion` objects; reopening
copies their cells into a :class:`ReportDraft`.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from .model import (
    CorrectionDocument,
    CorrectionOperation,
    DayAccount,
    DeviceConfig,
    DowntimeRecord,
    RecomputeStats,
    ReportDraft,
    ReportVersion,
    SegmentRecord,
    grids_cell_equal,
)
from .resolve import resolve_day_account
from .store import MemoryStore, Store
from .timegrid import UTC, ShiftSchedule, parse_instant


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


@dataclass
class ComputedGrid:
    cells: dict[tuple[str, str], DayAccount]
    stats: RecomputeStats | None = None

    def cell(self, device_id: str, shift_date: str) -> DayAccount | None:
        return self.cells.get((device_id, shift_date))

    def equals(self, other: ComputedGrid | dict | ReportVersion) -> tuple[bool, list[str]]:
        return grids_cell_equal(self.cells, other)


@dataclass
class IncrementalResult:
    cells: dict[tuple[str, str], DayAccount]
    stats: RecomputeStats
    affected_keys: list[tuple[str, str]]


@dataclass
class CorrectionIntake:
    correction: CorrectionDocument
    stale_relative_to_head: bool
    head_version_id: str | None
    message: str


class DailyReportService:
    def __init__(
        self,
        store: Store | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
        id_factory: Callable[[str], str] | None = None,
    ) -> None:
        self.store: Store = store or MemoryStore()
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._id_factory = id_factory or _new_id

    # ------------------------------------------------------------------
    # Device configuration
    # ------------------------------------------------------------------
    def register_device(
        self,
        device_id: str,
        timezone: str = "UTC",
        anchor_hour: int = 8,
        anchor_minute: int = 0,
    ) -> DeviceConfig:
        config = DeviceConfig(
            device_id=device_id,
            timezone=timezone,
            anchor_hour=anchor_hour,
            anchor_minute=anchor_minute,
        )
        self.store.upsert_device_config(config)
        return config

    def schedule_for(self, device_id: str) -> ShiftSchedule:
        config = self.store.get_device_config(device_id)
        if config is None:
            config = DeviceConfig(device_id=device_id)
            self.store.upsert_device_config(config)
        return ShiftSchedule(
            timezone_name=config.timezone,
            anchor_hour=config.anchor_hour,
            anchor_minute=config.anchor_minute,
        )

    def ensure_devices(self, device_ids: list[str]) -> None:
        for device_id in device_ids:
            if self.store.get_device_config(device_id) is None:
                self.register_device(device_id)

    # ------------------------------------------------------------------
    # Ingestion
    # ------------------------------------------------------------------
    def add_segment(
        self,
        segment: SegmentRecord | dict[str, Any] | None = None,
        *,
        segment_id: str | None = None,
        device_id: str | None = None,
        start: datetime | str | None = None,
        end: datetime | str | None = None,
        source: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> SegmentRecord:
        if isinstance(segment, SegmentRecord):
            record = segment
        elif isinstance(segment, dict):
            record = SegmentRecord(
                segment_id=str(
                    segment.get("segment_id") or segment.get("_id") or self._id_factory("seg")
                ),
                device_id=str(segment["device_id"]),
                start=parse_instant(
                    segment["start_utc"] if "start_utc" in segment else segment["start"]
                ),
                end=parse_instant(segment["end_utc"] if "end_utc" in segment else segment["end"]),
                source=segment.get("source"),
                ingested_at=parse_instant(segment["ingested_at"])
                if segment.get("ingested_at")
                else self._clock(),
                meta=dict(segment.get("meta") or {}),
            )
        else:
            if isinstance(segment, str) and segment_id is None:
                segment_id = segment
            if device_id is None or start is None or end is None:
                raise ValueError("add_segment requires a SegmentRecord/dict or device_id+start+end")
            record = SegmentRecord(
                segment_id=segment_id or self._id_factory("seg"),
                device_id=device_id,
                start=parse_instant(start),
                end=parse_instant(end),
                source=source,
                ingested_at=self._clock(),
                meta=meta or {},
            )
        if record.ingested_at is None:
            object.__setattr__(record, "ingested_at", self._clock())
        self.store.insert_segment(record)
        return record

    def add_segments(self, segments: list[SegmentRecord | dict[str, Any]]) -> list[SegmentRecord]:
        records = [self.add_segment(item) for item in segments]
        return records

    def add_downtime(
        self,
        record: DowntimeRecord | dict[str, Any] | None = None,
        *,
        downtime_id: str | None = None,
        device_id: str | None = None,
        start: datetime | str | None = None,
        end: datetime | str | None = None,
        reason: str | None = None,
    ) -> DowntimeRecord:
        if isinstance(record, DowntimeRecord):
            saved = record
        elif isinstance(record, dict):
            saved = DowntimeRecord(
                downtime_id=str(
                    record.get("downtime_id") or record.get("_id") or self._id_factory("down")
                ),
                device_id=str(record["device_id"]),
                start=parse_instant(record.get("start_utc") or record["start"]),
                end=parse_instant(record.get("end_utc") or record["end"]),
                reason=record.get("reason"),
                source=record.get("source"),
                ingested_at=self._clock(),
            )
        else:
            if device_id is None or start is None or end is None:
                raise ValueError("add_downtime requires a record/dict or device_id+start+end")
            saved = DowntimeRecord(
                downtime_id=downtime_id or self._id_factory("down"),
                device_id=device_id,
                start=parse_instant(start),
                end=parse_instant(end),
                reason=reason,
                ingested_at=self._clock(),
            )
        self.store.insert_downtime(saved)
        return saved

    def make_correction(
        self,
        correction_id: str | None,
        authority_at: datetime | str,
        operations: list[CorrectionOperation | dict[str, Any]],
        *,
        device_ids: list[str] | None = None,
        covers: list[tuple[str, date | str]] | None = None,
        authority_seq: int = 0,
        revision_id: str | None = None,
        signer: str | None = None,
        title: str | None = None,
    ) -> CorrectionDocument:
        ops: list[CorrectionOperation] = []
        for op in operations:
            if isinstance(op, CorrectionOperation):
                ops.append(op)
            else:
                intervals = [
                    (
                        parse_instant(iv["start_utc"] if "start_utc" in iv else iv["start"]),
                        parse_instant(iv["end_utc"] if "end_utc" in iv else iv["end"]),
                    )
                    if isinstance(iv, dict)
                    else (parse_instant(iv[0]), parse_instant(iv[1]))
                    for iv in op.get("intervals", [])
                ]
                ops.append(
                    CorrectionOperation(
                        op=str(op["op"]),
                        intervals=intervals,
                        segment_ids=list(op.get("segment_ids", [])),
                        note=op.get("note"),
                    )
                )
        normalized_covers: list[tuple[str, date]] = []
        for device_id, day in covers or []:
            normalized_covers.append(
                (device_id, day if isinstance(day, date) else date.fromisoformat(str(day)[:10]))
            )
        return CorrectionDocument(
            correction_id=correction_id or self._id_factory("corr"),
            authority_at=parse_instant(authority_at),
            operations=ops,
            device_ids=list(device_ids or []),
            covers=normalized_covers,
            authority_seq=authority_seq,
            revision_id=revision_id,
            signer=signer,
            ingested_at=self._clock(),
            title=title,
        )

    def submit_correction(self, correction: CorrectionDocument) -> CorrectionIntake:
        """Store a signed correction and report its authority freshness.

        A document whose authoritative signing time is older than the
        current signed head's basis horizon is recorded (append-only) but
        flagged ``stale_relative_to_head``: it must not overwrite the
        already-signed newer records.  The authority-ordered resolver
        still applies it correctly during any later recomputation.
        """
        self.store.insert_correction(correction)
        head = self.store.get_current_version()
        stale = False
        message = "correction accepted"
        if head is not None and head.basis_max_authority_at is not None:
            if correction.authority_at < head.basis_max_authority_at:
                stale = True
                message = (
                    "late supplement has older authority than the signed head; "
                    "it is stored but cannot override the newer signed records"
                )
        return CorrectionIntake(
            correction=correction,
            stale_relative_to_head=stale,
            head_version_id=head.version_id if head else None,
            message=message,
        )

    # ------------------------------------------------------------------
    # Key planning
    # ------------------------------------------------------------------
    def derive_keys(
        self,
        device_ids: list[str] | None = None,
        dates: list[date | str] | None = None,
    ) -> list[tuple[str, str]]:
        """Return the sorted ``(device_id, shift_date)`` grid scope.

        Devices are discovered from stored configuration and from the
        records/corrections themselves, so a service that only ingested
        data (without explicit ``register_device``) still produces a grid;
        unregistered devices default to UTC with the package shift anchor.
        """
        configs = self.store.list_device_configs()
        config_by_id = {config.device_id: config for config in configs}

        discovered: set[str] = set(config_by_id)
        for segment in self.store.all_segments():
            discovered.add(segment.device_id)
        for record in self.store.all_downtime():
            discovered.add(record.device_id)
        for correction in self.store.all_corrections():
            discovered.update(correction.device_ids)
            discovered.update(device_id for device_id, _ in correction.covers)

        if device_ids is not None:
            wanted = set(device_ids)
            discovered = {device_id for device_id in discovered if device_id in wanted}
            discovered.update(wanted)

        for device_id in sorted(discovered):
            if device_id not in config_by_id:
                config = DeviceConfig(device_id=device_id)
                self.store.upsert_device_config(config)
                config_by_id[device_id] = config

        keys: set[tuple[str, str]] = set()
        if dates:
            for device_id in sorted(discovered):
                for day in dates:
                    day = day if isinstance(day, date) else date.fromisoformat(str(day)[:10])
                    keys.add((device_id, day.isoformat()))
            return sorted(keys)

        # Derive the date range from every record touching each device.
        for device_id in sorted(discovered):
            config = config_by_id[device_id]
            schedule = ShiftSchedule(config.timezone, config.anchor_hour, config.anchor_minute)
            for segment in self.store.all_segments(device_id):
                for window in schedule.windows_intersecting(segment.start, segment.end):
                    keys.add((device_id, window.key))
            for record in self.store.all_downtime(device_id):
                for window in schedule.windows_intersecting(record.start, record.end):
                    keys.add((device_id, window.key))
            for correction in self.store.all_corrections(device_id):
                for covered_device, day in correction.covers:
                    if covered_device == device_id:
                        keys.add((device_id, day.isoformat()))
                for op in correction.operations:
                    for start, end in op.intervals:
                        for window in schedule.windows_intersecting(start, end):
                            keys.add((device_id, window.key))
        return sorted(keys)

    def affected_keys_for_segment(self, segment: SegmentRecord) -> list[tuple[str, str]]:
        self.ensure_devices([segment.device_id])
        schedule = self.schedule_for(segment.device_id)
        windows = schedule.windows_intersecting(segment.start, segment.end)
        return [(segment.device_id, window.key) for window in windows]

    def affected_keys_for_correction(self, correction: CorrectionDocument) -> list[tuple[str, str]]:
        keys: set[tuple[str, str]] = set(correction.covers_key_set())
        for device_id in correction.device_ids or [d for d, _ in correction.covers]:
            self.ensure_devices([device_id])
            schedule = self.schedule_for(device_id)
            for op in correction.operations:
                for start, end in op.intervals:
                    for window in schedule.windows_intersecting(start, end):
                        keys.add((device_id, window.key))
        return sorted(keys)

    # ------------------------------------------------------------------
    # Cell computation (scoped queries; this is the re-query boundary)
    # ------------------------------------------------------------------
    def compute_cell(self, device_id: str, shift_date: str) -> DayAccount:
        config = self.store.get_device_config(device_id) or DeviceConfig(device_id=device_id)
        day = date.fromisoformat(shift_date)
        schedule = ShiftSchedule(config.timezone, config.anchor_hour, config.anchor_minute)
        window = schedule.window_for_date(day)
        segments = self.store.segments_overlapping(device_id, window.start_utc, window.end_utc)
        downtime = self.store.downtime_overlapping(device_id, window.start_utc, window.end_utc)
        corrections = self.store.corrections_for_day(device_id, shift_date)
        return resolve_day_account(
            config,
            day,
            segments=segments,
            downtime_records=downtime,
            corrections=corrections,
        )

    def recompute_full(
        self,
        device_ids: list[str] | None = None,
        dates: list[date | str] | None = None,
    ) -> ComputedGrid:
        """Rebuild every grid cell from scoped queries over the whole store."""
        keys = self.derive_keys(device_ids, dates)
        cells: dict[tuple[str, str], DayAccount] = {}
        fetched = 0
        per_key: dict[str, int] = {}
        query_count = 0
        for device_id, shift_date in keys:
            config = self.store.get_device_config(device_id) or DeviceConfig(device_id=device_id)
            schedule = ShiftSchedule(config.timezone, config.anchor_hour, config.anchor_minute)
            window = schedule.window_for_date(date.fromisoformat(shift_date))
            segments = self.store.segments_overlapping(device_id, window.start_utc, window.end_utc)
            query_count += 1
            fetched += len(segments)
            per_key[f"{device_id}@{shift_date}"] = len(segments)
            downtime = self.store.downtime_overlapping(device_id, window.start_utc, window.end_utc)
            query_count += 1
            corrections = self.store.corrections_for_day(device_id, shift_date)
            query_count += 1
            cells[(device_id, shift_date)] = resolve_day_account(
                config,
                shift_date,
                segments=segments,
                downtime_records=downtime,
                corrections=corrections,
            )
        total_batch = self.store.count_segments(
            device_ids[0] if device_ids and len(device_ids) == 1 else None
        )
        stats = RecomputeStats(
            mode="full",
            segment_docs_fetched=fetched,
            full_batch_segment_docs=max(total_batch, fetched),
            affected_keys=keys,
            reused_keys=[],
            per_key_fetched=per_key,
            query_count=query_count,
        )
        return ComputedGrid(cells=cells, stats=stats)

    def recompute_incremental(
        self,
        affected_keys: list[tuple[str, str]],
        base: ReportVersion | dict[tuple[str, str], DayAccount] | ComputedGrid,
        *,
        full_batch_segment_docs: int | None = None,
    ) -> IncrementalResult:
        """Recompute only ``affected_keys`` via scoped queries; reuse the rest.

        Unaffected cells are copied from ``base`` unchanged, so the result
        is a complete grid whose unaffected cells are object-identical and
        whose affected cells use the exact same resolver as full recompute.
        """
        if isinstance(base, ReportVersion):
            base_cells: dict[tuple[str, str], DayAccount] = {
                account.key: account for account in base.accounts
            }
        elif isinstance(base, ComputedGrid):
            base_cells = dict(base.cells)
        else:
            base_cells = dict(base)

        affected = sorted(set(affected_keys))
        cells = dict(base_cells)
        fetched = 0
        per_key: dict[str, int] = {}
        query_count = 0
        for device_id, shift_date in affected:
            config = self.store.get_device_config(device_id) or DeviceConfig(device_id=device_id)
            schedule = ShiftSchedule(config.timezone, config.anchor_hour, config.anchor_minute)
            window = schedule.window_for_date(date.fromisoformat(shift_date))
            segments = self.store.segments_overlapping(device_id, window.start_utc, window.end_utc)
            query_count += 1
            fetched += len(segments)
            per_key[f"{device_id}@{shift_date}"] = len(segments)
            downtime = self.store.downtime_overlapping(device_id, window.start_utc, window.end_utc)
            query_count += 1
            corrections = self.store.corrections_for_day(device_id, shift_date)
            query_count += 1
            cells[(device_id, shift_date)] = resolve_day_account(
                config,
                shift_date,
                segments=segments,
                downtime_records=downtime,
                corrections=corrections,
            )

        reused = sorted(key for key in base_cells if key not in set(affected))
        if full_batch_segment_docs is None:
            full_batch_segment_docs = self.store.count_segments()
        stats = RecomputeStats(
            mode="incremental",
            segment_docs_fetched=fetched,
            full_batch_segment_docs=full_batch_segment_docs,
            affected_keys=affected,
            reused_keys=reused,
            per_key_fetched=per_key,
            query_count=query_count,
        )
        return IncrementalResult(cells=cells, stats=stats, affected_keys=affected)

    def incremental_for_segment(
        self,
        segment: SegmentRecord,
        base: ReportVersion | dict[tuple[str, str], DayAccount] | ComputedGrid,
        *,
        full_batch_segment_docs: int | None = None,
    ) -> IncrementalResult:
        keys = self.affected_keys_for_segment(segment)
        return self.recompute_incremental(
            keys, base, full_batch_segment_docs=full_batch_segment_docs
        )

    # ------------------------------------------------------------------
    # Signing / versions / reopening
    # ------------------------------------------------------------------
    def sign_grid(
        self,
        cells: dict[tuple[str, str], DayAccount] | ComputedGrid,
        *,
        signer: str | None = None,
        revision_id: str | None = None,
        parent_version_id: str | None = None,
        note: str | None = None,
        publish: bool = True,
        expected_head_version_id: str | None = None,
    ) -> ReportVersion:
        cell_map = cells.cells if isinstance(cells, ComputedGrid) else cells
        if not cell_map:
            raise ValueError("cannot sign an empty report grid")
        existing = self.store.list_versions()
        version_seq = max((v.version_seq for v in existing), default=0) + 1
        version_id = self._id_factory("rv")
        all_corrections = self.store.all_corrections()
        basis_max = max((c.authority_at for c in all_corrections), default=None)
        basis_fp = "".join(
            cell.basis_fingerprint or "" for cell in sorted(cell_map.values(), key=lambda c: c.key)
        )
        version = ReportVersion(
            version_id=version_id,
            version_seq=version_seq,
            signed_at=self._clock(),
            accounts=[cell_map[key] for key in sorted(cell_map)],
            signer=signer,
            revision_id=revision_id or self._id_factory("rev"),
            parent_version_id=parent_version_id
            or (self.store.get_head_version_id() if publish else None),
            status="signed",
            basis_max_authority_at=basis_max,
            basis_fingerprint=basis_fp[:32],
            note=note,
        )
        self.store.insert_version(version)
        if publish:
            if expected_head_version_id is not None:
                ok = self.store.cas_head(
                    expected_head_version_id, version.version_id, version.revision_id
                )
                if not ok:
                    # The version is still stored and readable; surface the
                    # fencing failure rather than silently publishing over.
                    raise RuntimeError(
                        "head CAS failed: expected "
                        f"{expected_head_version_id}, current "
                        f"{self.store.get_head_version_id()}"
                    )
            else:
                self.store.publish_head(version.version_id, version.revision_id)
        return version

    def current_version(self) -> ReportVersion | None:
        return self.store.get_current_version()

    def current_grid(self) -> dict[tuple[str, str], DayAccount]:
        version = self.current_version()
        return {account.key: account for account in version.accounts} if version else {}

    def get_version(self, version_id: str) -> ReportVersion | None:
        return self.store.get_version(version_id)

    def list_versions(self) -> list[ReportVersion]:
        return self.store.list_versions()

    def get_day_account(
        self, device_id: str, shift_date: str, version_id: str | None = None
    ) -> DayAccount | None:
        version = self.store.get_version(version_id) if version_id else self.current_version()
        if version is None:
            return None
        return version.account(device_id, shift_date)

    def reopen_version(
        self,
        version_id: str,
        *,
        draft_id: str | None = None,
        note: str | None = None,
        keys: list[tuple[str, str]] | None = None,
    ) -> ReportDraft:
        """Open an independent editable draft copied from a signed version.

        Each signed version can be reopened separately; the source version
        stays immutable and every draft has its own id.
        """
        version = self.store.get_version(version_id)
        if version is None:
            raise KeyError(f"unknown signed version {version_id}")
        cells = {account.key: account for account in version.accounts}
        if keys is not None:
            wanted = set(keys)
            cells = {key: cell for key, cell in cells.items() if key in wanted}
        draft = ReportDraft(
            draft_id=draft_id or self._id_factory("draft"),
            created_at=self._clock(),
            cells=cells,
            base_version_id=version.version_id,
            revision_id=version.revision_id,
            note=note or f"reopened from {version.version_id}",
        )
        self.store.save_draft(draft)
        return draft

    def refresh_draft_cell(
        self, draft: ReportDraft, device_id: str, shift_date: str
    ) -> ReportDraft:
        draft.cells[(device_id, shift_date)] = self.compute_cell(device_id, shift_date)
        self.store.save_draft(draft)
        return draft

    def sign_draft(
        self,
        draft: ReportDraft,
        *,
        signer: str | None = None,
        revision_id: str | None = None,
        note: str | None = None,
        publish: bool = True,
    ) -> ReportVersion:
        return self.sign_grid(
            draft.cells,
            signer=signer,
            revision_id=revision_id,
            parent_version_id=draft.base_version_id,
            note=note or draft.note,
            publish=publish,
        )

    # ------------------------------------------------------------------
    # Convenience: one-shot report for the current store state
    # ------------------------------------------------------------------
    def build_and_sign(
        self,
        *,
        signer: str | None = None,
        revision_id: str | None = None,
        device_ids: list[str] | None = None,
        dates: list[date | str] | None = None,
    ) -> tuple[ComputedGrid, ReportVersion]:
        grid = self.recompute_full(device_ids=device_ids, dates=dates)
        version = self.sign_grid(grid.cells, signer=signer, revision_id=revision_id)
        return grid, version
