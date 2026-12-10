"""The two bench indexes, their reconciliation, and the indexer.

* Normal index: partitioned by (PatientID, StudyDate); distinguishes a
  genuinely empty description from one that was never requested.
* Detail (text) index: only for records whose Modality is one of the
  selected device kinds; holds the text of the requested sub-sequence
  item.

Both indexes are derived from per-file records. Within one delivery, the
entries for a given file in the two indexes always carry the same
generation, or the item is flagged pending (待核). Re-delivering one
partition never reads files from other partitions.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from .ledger import ReadLedger
from .reader import (
    DEFAULT_DEFER_SIZE,
    DetailSpec,
    FileRecord,
    read_control_record,
    scan_detail,
)


@dataclass
class NormalEntry:
    file_key: str
    modality: str | None
    description_state: str
    description: str | None
    generation: str
    pending: bool


@dataclass
class DetailEntry:
    file_key: str
    text: str | None
    generation: str
    pending: bool


@dataclass
class NormalIndex:
    # (patient_id, study_date) -> {file_key: NormalEntry}
    partitions: dict[tuple[str, str], dict[str, NormalEntry]] = field(
        default_factory=dict
    )

    def entry_for(self, file_key: str) -> NormalEntry | None:
        for entries in self.partitions.values():
            if file_key in entries:
                return entries[file_key]
        return None


@dataclass
class DetailIndex:
    entries: dict[str, DetailEntry] = field(default_factory=dict)


@dataclass
class ReconcileReport:
    mismatches: list[str] = field(default_factory=list)
    pending: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.mismatches


@dataclass
class Delivery:
    normal: NormalIndex
    detail: DetailIndex
    report: ReconcileReport
    changed: list[str]  # file_keys whose indexed content changed


def reconcile(
    normal: NormalIndex, detail: DetailIndex, modalities: set[str]
) -> ReconcileReport:
    """Cross-check the two indexes: related entries must come from the
    same generation, or be flagged pending on both sides."""
    report = ReconcileReport()
    normal_entries = {
        entry.file_key: entry
        for entries in normal.partitions.values()
        for entry in entries.values()
    }
    for file_key, detail_entry in detail.entries.items():
        normal_entry = normal_entries.get(file_key)
        if normal_entry is None:
            report.mismatches.append(f"{file_key}: detail entry without normal entry")
            continue
        if normal_entry.pending or detail_entry.pending:
            report.pending.append(file_key)
        elif normal_entry.generation != detail_entry.generation:
            report.mismatches.append(
                f"{file_key}: generation mismatch between indexes"
            )
    for file_key, normal_entry in normal_entries.items():
        if normal_entry.pending:
            if file_key not in report.pending:
                report.pending.append(file_key)
            continue
        if (
            normal_entry.modality in modalities
            and file_key not in detail.entries
        ):
            report.mismatches.append(
                f"{file_key}: modality selected but no detail entry"
            )
    return report


def build_indexes(
    records: Iterable[FileRecord], modalities: set[str]
) -> tuple[NormalIndex, DetailIndex]:
    normal = NormalIndex()
    detail = DetailIndex()
    for record in records:
        entry = NormalEntry(
            file_key=record.file_key,
            modality=record.modality,
            description_state=record.description_state,
            description=record.description,
            generation=record.digest,
            pending=record.pending,
        )
        normal.partitions.setdefault(record.partition, {})[entry.file_key] = entry
        if record.modality in modalities:
            detail.entries[record.file_key] = DetailEntry(
                file_key=record.file_key,
                text=record.detail_text,
                generation=record.digest,
                pending=record.pending,
            )
    return normal, detail


class BenchIndexer:
    def __init__(
        self,
        root: str | os.PathLike[str],
        modalities: Iterable[str],
        store_path: str | os.PathLike[str] | None = None,
        want_description: bool = True,
        detail_spec: DetailSpec | None = None,
        defer_size: int = DEFAULT_DEFER_SIZE,
        ledger: ReadLedger | None = None,
        stability_retries: int = 2,
    ) -> None:
        self.root = Path(root)
        self.modalities = set(modalities)
        self.store_path = Path(store_path) if store_path else None
        self.want_description = want_description
        self.detail_spec = detail_spec or DetailSpec()
        self.defer_size = defer_size
        self.ledger = ledger or ReadLedger()
        self.stability_retries = stability_retries
        self.records: dict[str, FileRecord] = {}
        self._delivered_content: dict[str, tuple] = {}
        if self.store_path and self.store_path.exists():
            self._load_store()

    # -- persistence ---------------------------------------------------

    def _load_store(self) -> None:
        data = json.loads(self.store_path.read_text())
        for relpath, fields in data["records"].items():
            self.records[relpath] = FileRecord(relpath=relpath, **fields)
        self._delivered_content = {
            key: tuple(value) for key, value in data["delivered"].items()
        }

    def save_store(self) -> None:
        if not self.store_path:
            return
        data = {
            "records": {
                relpath: {
                    k: v
                    for k, v in vars(record).items()
                    if k != "relpath"
                }
                for relpath, record in self.records.items()
            },
            "delivered": {
                key: list(value)
                for key, value in self._delivered_content.items()
            },
        }
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        self.store_path.write_text(json.dumps(data, indent=1))

    # -- file access ----------------------------------------------------

    def _opener(self, path):
        return self.ledger.open(path)

    def _list_files(self) -> list[Path]:
        return sorted(self.root.rglob("*.dcm"))

    def _relpath(self, path: Path) -> str:
        return str(path.relative_to(self.root))

    def _is_fresh(self, path: Path, relpath: str) -> bool:
        record = self.records.get(relpath)
        if record is None:
            return False
        stat = path.stat()
        return (
            record.size == stat.st_size
            and record.mtime_ns == stat.st_mtime_ns
            and record.detail_scanned
        )

    def _read_stable(self, path: Path, relpath: str) -> FileRecord:
        """Read a full record (control + detail in one generation). If the
        file keeps changing under us, flag it pending instead of picking
        an arbitrary generation."""
        record = None
        for _ in range(self.stability_retries + 1):
            before = path.stat()
            record = read_control_record(
                path,
                relpath,
                self._opener,
                self.want_description,
                self.detail_spec,
                self.defer_size,
            )
            if record.modality in self.modalities:
                scan_detail(path, record, self._opener, self.detail_spec)
            else:
                record.detail_scanned = True
            after = path.stat()
            if (
                before.st_size == after.st_size
                and before.st_mtime_ns == after.st_mtime_ns
            ):
                record.pending = False
                return record
        record.pending = True
        return record

    # -- deliveries ------------------------------------------------------

    def _scope_files(
        self, partitions: set[tuple[str, str]] | None
    ) -> list[Path]:
        if partitions is None:
            return self._list_files()
        # Only files whose stored record sits in a requested partition;
        # files in other partitions are never even opened.
        return [
            self.root / relpath
            for relpath, record in self.records.items()
            if record.partition in partitions and (self.root / relpath).exists()
        ]

    def deliver(
        self,
        partitions: Iterable[tuple[str, str]] | None = None,
        between: Callable[[], None] | None = None,
    ) -> Delivery:
        """Produce both reconciled indexes.

        ``partitions`` limits the delivery to the given (PatientID,
        StudyDate) partitions; other partitions are served from the store
        with zero file reads. ``between`` is a test hook invoked between
        the two index passes.
        """
        scope = set(partitions) if partitions is not None else None
        files = self._scope_files(scope)

        # Pass 1: control elements for the normal index.
        scanned: dict[str, FileRecord] = {}
        for path in files:
            relpath = self._relpath(path)
            if self._is_fresh(path, relpath):
                scanned[relpath] = self.records[relpath]
            else:
                record = read_control_record(
                    path,
                    relpath,
                    self._opener,
                    self.want_description,
                    self.detail_spec,
                    self.defer_size,
                )
                if record.modality not in self.modalities:
                    record.detail_scanned = True
                scanned[relpath] = record
                self.records[relpath] = record

        if between is not None:
            between()

        # Pass 2: detail text for records with a selected device kind.
        for relpath, record in scanned.items():
            if record.modality not in self.modalities or record.pending:
                continue
            path = self.root / relpath
            if not path.exists():
                record.pending = True
                continue
            stat = path.stat()
            replaced = (
                stat.st_size != record.size or stat.st_mtime_ns != record.mtime_ns
            )
            if replaced:
                # The file was replaced between the two passes: re-read it
                # so both indexes draw on one and the same generation, or
                # flag the item pending if no stable generation exists.
                record = self._read_stable(path, relpath)
                self.records[relpath] = record
                scanned[relpath] = record
            elif not record.detail_scanned:
                scan_detail(path, record, self._opener, self.detail_spec)

        normal, detail = build_indexes(self.records.values(), self.modalities)
        report = reconcile(normal, detail, self.modalities)

        changed = sorted(
            record.file_key
            for record in self.records.values()
            if self._delivered_content.get(record.file_key)
            != record.content_key()
        )
        for record in self.records.values():
            self._delivered_content[record.file_key] = record.content_key()
        self.save_store()
        return Delivery(normal=normal, detail=detail, report=report, changed=changed)
