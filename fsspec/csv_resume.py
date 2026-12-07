"""Resumable quoted-CSV reception over fsspec byte ranges.

Small CSV tables are fetched as concurrent byte ranges through fsspec.  Each
record is archived under the range interval that contains its first byte, so
the original byte span of every record -- including records whose line ending
sits inside a quoted field -- survives restarts.

The framing scanner is quote aware.  A CR/LF outside double quotes ends a
record; a newline inside quotes is data.  Chunk boundaries may split a UTF-8
multibyte sequence or a two-byte ``\\r\\n`` ending, so the framer keeps
cross-chunk carry state and complete records are decoded only after their
full byte span has been reassembled.

Reception is ordered by true record order.  Later intervals may be fetched by
worker threads before earlier ones are consumed, but records are handed to
the business sink and confirmed strictly in sequence: an unconfirmed earlier
record blocks every later record.  Confirmation receipts are persisted in a
versioned ledger keyed by source path and partition version.  Byte-range
evidence from one version can never confirm another version, while ledgers of
already published older versions remain on disk and readable.

The plain single-threaded entry point :func:`read_csv_records` remains
available for callers that only need a sequential parse.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import fsspec

__all__ = [
    "CSVResumeError",
    "ReceptionStopped",
    "LedgerVersionError",
    "ReadRange",
    "FramedSpan",
    "Record",
    "ReceiptEntry",
    "ImportReport",
    "CSVRecordFramer",
    "RecordSink",
    "InMemoryCSVTable",
    "plan_intervals",
    "owner_interval",
    "parse_record_fields",
    "read_csv_records",
    "ReadRangeRecorder",
    "RecordingFileSystem",
    "ReceiptLedger",
    "LedgerStore",
    "ResumableCSVImporter",
    "import_csv_resumable",
]

LEDGER_FORMAT = "fsspec-csv-resume-ledger/1"
STATUS_ARCHIVED = "archived"
STATUS_CONFIRMED = "confirmed"


class CSVResumeError(Exception):
    """Base class for resumable CSV reception errors."""


class ReceptionStopped(Exception):
    """Control-flow signal raised by a hook to stop before confirmation."""


class LedgerVersionError(CSVResumeError):
    """Raised when range evidence from one version touches another ledger."""


@dataclass
class ReadRange:
    """One actual ``cat_file`` byte-range request issued to an fsspec FS."""

    path: str
    start: int | None
    end: int | None
    thread_id: int
    order: int
    done: bool = False
    error: str | None = None
    started_at: float = field(default_factory=time.monotonic)
    finished_at: float | None = None

    def as_tuple(self) -> tuple[int | None, int | None]:
        return (self.start, self.end)


@dataclass
class FramedSpan:
    """A complete record span in absolute file byte coordinates."""

    start: int
    end: int
    raw: bytes


@dataclass
class Record:
    """One CSV record with its original byte range and owning interval."""

    seq: int
    start: int
    end: int
    interval_start: int
    interval_end: int
    raw: bytes
    fields: list[str]
    version: str | None = None
    encoding: str = "utf-8"

    @property
    def byte_range(self) -> tuple[int, int]:
        """Exclusive ``[start, end)`` byte span of the record."""

        return (self.start, self.end)

    @property
    def interval(self) -> tuple[int, int]:
        """The fetched interval that owns the record start byte."""

        return (self.interval_start, self.interval_end)

    @property
    def identity(self) -> tuple[str, int, int]:
        """Stable identity within a partition version: version + byte range."""

        return (self.version or "", self.start, self.end)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.raw).hexdigest()

    def evidence(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "start": self.start,
            "end": self.end,
            "interval_start": self.interval_start,
            "interval_end": self.interval_end,
            "sha256": self.sha256,
        }


@dataclass
class ReceiptEntry:
    """Persisted range evidence and confirmation state for one record."""

    seq: int
    start: int
    end: int
    interval_start: int
    interval_end: int
    sha256: str
    status: str = STATUS_ARCHIVED
    confirmed_at: str | None = None

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> ReceiptEntry:
        return cls(
            seq=int(payload["seq"]),
            start=int(payload["start"]),
            end=int(payload["end"]),
            interval_start=int(payload["interval_start"]),
            interval_end=int(payload["interval_end"]),
            sha256=str(payload["sha256"]),
            status=str(payload.get("status", STATUS_ARCHIVED)),
            confirmed_at=payload.get("confirmed_at"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "start": self.start,
            "end": self.end,
            "interval_start": self.interval_start,
            "interval_end": self.interval_end,
            "sha256": self.sha256,
            "status": self.status,
            "confirmed_at": self.confirmed_at,
        }


@dataclass
class ImportReport:
    """Outcome of one reception run."""

    path: str
    version: str
    size: int
    intervals: list[tuple[int, int]]
    records: list[Record]
    delivered_seqs: list[int]
    confirmed_seqs: list[int]
    skipped_confirmed_seqs: list[int]
    read_ranges: list[ReadRange]
    stopped: bool = False
    stop_reason: str | None = None


class RecordSink(Protocol):
    """Business ingestion side of the receiver.

    Implementations should be idempotent on ``record.identity`` because a
    record can be ingested again after a stop between ingestion and durable
    confirmation.
    """

    def ingest(self, record: Record) -> None: ...


def _now() -> str:
    return datetime.now(UTC).isoformat()


def plan_intervals(size: int, chunk_size: int) -> list[tuple[int, int]]:
    """Split ``[0, size)`` into contiguous byte ranges of at most chunk_size."""

    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    if size < 0:
        raise ValueError("size must be negative")
    if size == 0:
        return []
    return [
        (start, min(start + chunk_size, size)) for start in range(0, size, chunk_size)
    ]


def owner_interval(intervals: list[tuple[int, int]], offset: int) -> tuple[int, int]:
    """Return the interval whose ``[start, end)`` contains ``offset``.

    Records are archived by their start byte, so this is the ownership rule.
    """

    if not intervals:
        return (0, offset)
    owner = intervals[-1]
    for interval in intervals:
        if interval[0] <= offset < interval[1]:
            return interval
        if interval[0] <= offset:
            owner = interval
    return owner


def parse_record_fields(raw: bytes, encoding: str = "utf-8") -> list[str]:
    """Decode one complete record span and parse its CSV fields.

    The record bytes are complete (cross-chunk splits already reassembled),
    so decoding a whole record never sees a split UTF-8 sequence.  A
    ``TextIOWrapper`` with ``newline=""`` gives the csv module the standard
    newline handling, including newlines embedded inside quoted fields.
    """

    stream = io.TextIOWrapper(io.BytesIO(raw), encoding=encoding, newline="")
    reader = csv.reader(stream)
    rows = list(reader)
    if not rows:
        return []
    return rows[0]


class CSVRecordFramer:
    """Quote-aware incremental framer fed with chunks in file order.

    ``feed`` returns zero or more complete :class:`FramedSpan` objects with
    absolute offsets.  Quote state is tracked per byte with the standard
    doubled-quote rule (each ``"`` toggles, so ``""`` toggles twice and stays
    inside the field).  A ``\\r`` at the very end of a chunk is deferred: the
    next byte decides between a bare CR terminator and the first half of
    ``\\r\\n``.
    """

    def __init__(self) -> None:
        self._record = bytearray()
        self._record_start: int | None = None
        self._in_quotes = False
        self._cr_pending = False
        self._fed_end = 0

    def feed(self, data: bytes, base_offset: int) -> list[FramedSpan]:
        spans: list[FramedSpan] = []
        self._fed_end = base_offset + len(data)
        index = 0
        length = len(data)

        while index < length:
            byte = data[index]
            absolute = base_offset + index

            if self._cr_pending:
                self._cr_pending = False
                if byte == 0x0A:
                    # The deferred CR (previous chunk's last byte) plus this LF
                    # form a two-byte CRLF terminator.
                    self._record.append(byte)
                    spans.append(self._emit(absolute + 1))
                    index += 1
                    continue
                # The deferred CR was a bare CR terminator ending at absolute.
                spans.append(self._emit(absolute))
                continue

            if self._record_start is None:
                self._record_start = absolute
            self._record.append(byte)

            if self._in_quotes:
                if byte == 0x22:
                    self._in_quotes = False
                index += 1
                continue

            if byte == 0x22:
                self._in_quotes = True
                index += 1
            elif byte == 0x0A:
                spans.append(self._emit(absolute + 1))
                index += 1
            elif byte == 0x0D:
                if index + 1 < length:
                    if data[index + 1] == 0x0A:
                        self._record.append(data[index + 1])
                        spans.append(self._emit(base_offset + index + 2))
                        index += 2
                    else:
                        spans.append(self._emit(absolute + 1))
                        index += 1
                else:
                    # CR is the last byte of this chunk; wait for the next chunk
                    # to see whether an LF follows.
                    self._cr_pending = True
                    index += 1
            else:
                index += 1

        return spans

    def finish(self) -> list[FramedSpan]:
        """Emit a trailing record that has no final line ending."""

        if self._record_start is not None:
            return [self._emit(self._fed_end)]
        return []

    def _emit(self, end: int) -> FramedSpan:
        start = self._record_start if self._record_start is not None else 0
        span = FramedSpan(start=start, end=end, raw=bytes(self._record))
        self._record = bytearray()
        self._record_start = None
        self._in_quotes = False
        self._cr_pending = False
        return span


def _resolve_fs(path: str, fs: Any | None) -> Any:
    if fs is not None:
        return fs
    if "://" in str(path):
        from fsspec.core import url_to_fs

        resolved_fs, _ = url_to_fs(path)
        return resolved_fs
    return fsspec.filesystem("file")


def _file_size(fs: Any, path: str) -> int:
    info: Any = None
    try:
        info = fs.info(path)
    except Exception:  # noqa: BLE001 - fall back to size() on sparse FS
        info = None
    if isinstance(info, dict) and info.get("size") is not None:
        return int(info["size"])
    return int(fs.size(path))


def read_csv_records(
    path: str,
    *,
    fs: Any | None = None,
    encoding: str = "utf-8",
) -> list[Record]:
    """Plain single-threaded CSV reader: one full read, sequential framing.

    Returns :class:`Record` objects in true record order with absolute byte
    ranges.  Every record is attributed to the single full-file interval
    ``(0, file_size)`` because no range chunking is performed.
    """

    resolved_fs = _resolve_fs(path, fs)
    data = resolved_fs.cat_file(path)
    framer = CSVRecordFramer()
    spans = framer.feed(data, 0) + framer.finish()
    size = len(data)
    records: list[Record] = []
    for seq, span in enumerate(spans):
        fields = parse_record_fields(span.raw, encoding)
        records.append(
            Record(
                seq=seq,
                start=span.start,
                end=span.end,
                interval_start=0,
                interval_end=size,
                raw=span.raw,
                fields=fields,
                version=None,
                encoding=encoding,
            )
        )
    return records


class ReadRangeRecorder:
    """Thread-safe log of byte-range requests plus a wait predicate."""

    def __init__(self) -> None:
        self.reads: list[ReadRange] = []
        self._condition = threading.Condition(threading.Lock())
        self._order = 0

    def begin(self, path: str, start: int | None, end: int | None) -> ReadRange:
        with self._condition:
            self._order += 1
            entry = ReadRange(
                path=str(path),
                start=start,
                end=end,
                thread_id=threading.get_ident(),
                order=self._order,
            )
            self.reads.append(entry)
            self._condition.notify_all()
            return entry

    def finish(self, entry: ReadRange, error: str | None = None) -> None:
        with self._condition:
            entry.done = error is None
            entry.error = error
            entry.finished_at = time.monotonic()
            self._condition.notify_all()

    def wait_for(
        self,
        predicate: Callable[[ReadRange], bool],
        timeout: float = 10.0,
    ) -> ReadRange | None:
        deadline = time.monotonic() + timeout
        with self._condition:
            while True:
                for entry in self.reads:
                    if predicate(entry):
                        return entry
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._condition.wait(remaining)

    def ranges_for(self, path: str | None = None) -> list[ReadRange]:
        with self._condition:
            if path is None:
                return list(self.reads)
            target = str(path)
            return [entry for entry in self.reads if entry.path == target]


class RecordingFileSystem:
    """Wrap an fsspec filesystem and record every ``cat_file`` range call."""

    def __init__(
        self, fs: Any | None = None, recorder: ReadRangeRecorder | None = None
    ):
        self.fs = fs if fs is not None else fsspec.filesystem("file")
        self.recorder = recorder or ReadRangeRecorder()

    def cat_file(
        self, path: str, start: int | None = None, end: int | None = None, **kwargs: Any
    ) -> bytes:
        entry = self.recorder.begin(path, start, end)
        try:
            result = self.fs.cat_file(path, start=start, end=end, **kwargs)
        except BaseException as exc:  # noqa: BLE001 - record and re-raise
            self.recorder.finish(entry, error=repr(exc))
            raise
        self.recorder.finish(entry)
        return result

    def size(self, path: str) -> int:
        return self.fs.size(path)

    def info(self, path: str, **kwargs: Any) -> dict[str, Any]:
        return self.fs.info(path, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.fs, name)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(
        f".{path.name}.tmp-{os.getpid()}-{threading.get_ident()}"
    )
    try:
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        os.replace(temporary, path)
    except BaseException:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


class ReceiptLedger:
    """Persistent per-``(path, version)`` record-range receipt ledger.

    The JSON document is the published reception account: it records the
    original byte range and owning interval of every archived record and the
    durable confirmation state.  Writes are atomic and locked within the
    process; a new :class:`LedgerStore` reopened against the same directory
    sees the same evidence and state.
    """

    def __init__(
        self,
        store: LedgerStore,
        path: str,
        version: str,
        file_path: Path,
    ) -> None:
        self.store = store
        self.path = str(path)
        self.version = str(version)
        self.file_path = Path(file_path)
        self._lock = threading.RLock()
        self._data = self._load()

    def _load(self) -> dict[str, Any]:
        if self.file_path.exists():
            try:
                payload = json.loads(self.file_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError) as exc:
                raise CSVResumeError(
                    f"unreadable ledger {self.file_path}: {exc}"
                ) from exc
            payload.setdefault("records", {})
            payload.setdefault("published", False)
            return payload
        return {
            "format": LEDGER_FORMAT,
            "path": self.path,
            "version": self.version,
            "published": False,
            "created_at": _now(),
            "updated_at": None,
            "records": {},
        }

    def _flush_locked(self) -> None:
        self._data["format"] = LEDGER_FORMAT
        self._data["path"] = self.path
        self._data["version"] = self.version
        self._data["updated_at"] = _now()
        _atomic_write_json(self.file_path, self._data)

    def _check_version(self, record: Record) -> None:
        if record.version is not None and str(record.version) != self.version:
            raise LedgerVersionError(
                f"record version {record.version!r} cannot use ledger version "
                f"{self.version!r} for {self.path!r}; old range evidence must not "
                "confirm a new partition version"
            )

    def register(self, record: Record) -> ReceiptEntry:
        """Archive a record's original range evidence (idempotent)."""

        with self._lock:
            self._check_version(record)
            key = str(record.seq)
            evidence = record.evidence()
            existing = self._data["records"].get(key)
            if existing is None:
                entry = {
                    **evidence,
                    "status": STATUS_ARCHIVED,
                    "confirmed_at": None,
                }
                self._data["records"][key] = entry
                self._flush_locked()
                return ReceiptEntry.from_dict(entry)
            for field_name in (
                "start",
                "end",
                "interval_start",
                "interval_end",
                "sha256",
            ):
                if existing.get(field_name) != evidence[field_name]:
                    raise CSVResumeError(
                        f"seq={record.seq} range evidence disagrees with the persisted "
                        f"ledger for version {self.version!r}"
                    )
            return ReceiptEntry.from_dict(existing)

    def confirm(self, record: Record) -> ReceiptEntry:
        """Durably confirm a record in true record order."""

        with self._lock:
            self._check_version(record)
            key = str(record.seq)
            entry = self._data["records"].get(key)
            if entry is None:
                raise CSVResumeError(
                    f"cannot confirm seq={record.seq} before its range is archived"
                )
            if (int(entry["start"]), int(entry["end"])) != (record.start, record.end):
                raise LedgerVersionError(
                    f"seq={record.seq} persisted range {entry['start']}:{entry['end']} "
                    f"does not match offered range {record.start}:{record.end}; refusing "
                    "to confirm with stale range evidence"
                )
            entry["status"] = STATUS_CONFIRMED
            entry["confirmed_at"] = _now()
            self._flush_locked()
            return ReceiptEntry.from_dict(entry)

    def is_confirmed(self, seq: int) -> bool:
        with self._lock:
            entry = self._data["records"].get(str(seq))
            return bool(entry and entry.get("status") == STATUS_CONFIRMED)

    def get(self, seq: int) -> ReceiptEntry | None:
        with self._lock:
            entry = self._data["records"].get(str(seq))
            return ReceiptEntry.from_dict(entry) if entry else None

    def confirmed_seqs(self) -> list[int]:
        with self._lock:
            return sorted(
                int(seq)
                for seq, entry in self._data["records"].items()
                if entry.get("status") == STATUS_CONFIRMED
            )

    def archived_seqs(self) -> list[int]:
        with self._lock:
            return sorted(int(seq) for seq in self._data["records"])

    def snapshot(self) -> dict[str, Any]:
        """Return a deep JSON copy of the ledger state for inspection."""

        with self._lock:
            return json.loads(json.dumps(self._data, ensure_ascii=False))

    @property
    def published(self) -> bool:
        with self._lock:
            return bool(self._data.get("published"))

    def publish(self) -> Path:
        """Mark the account published and keep an immutable published copy."""

        with self._lock:
            self._data["published"] = True
            self._flush_locked()
            destination = self.store.published_snapshot_path(self.path, self.version)
            _atomic_write_json(destination, self._data)
            return destination


class LedgerStore:
    """On-disk collection of versioned reception ledgers for source paths."""

    def __init__(self, state_dir: str | os.PathLike[str]):
        self.root = Path(state_dir)
        self.ledger_dir = self.root / "ledgers"
        self.published_dir = self.root / "published"
        self._cache: dict[tuple[str, str], ReceiptLedger] = {}
        self._cache_lock = threading.Lock()

    @staticmethod
    def key_for(path: str) -> str:
        resolved = os.path.abspath(os.fspath(path))
        return hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:16]

    def ledger_file(self, path: str, version: str) -> Path:
        return self.ledger_dir / self.key_for(path) / f"{version}.json"

    def published_snapshot_path(self, path: str, version: str) -> Path:
        return self.published_dir / self.key_for(path) / f"{version}.json"

    def ledger_for(self, path: str, version: str) -> ReceiptLedger:
        cache_key = (self.key_for(path), str(version))
        with self._cache_lock:
            ledger = self._cache.get(cache_key)
            if ledger is None:
                ledger = ReceiptLedger(
                    self,
                    path,
                    version,
                    self.ledger_file(path, version),
                )
                self._cache[cache_key] = ledger
            return ledger

    def load(self, path: str, version: str) -> ReceiptLedger:
        """Open the persisted ledger for ``path`` and ``version``."""

        return self.ledger_for(path, version)

    def list_versions(self, path: str) -> list[str]:
        directory = self.ledger_dir / self.key_for(path)
        if not directory.is_dir():
            return []
        return sorted(path.stem for path in directory.glob("*.json"))

    def history(self, path: str) -> list[dict[str, Any]]:
        """Summarize every retained version account for ``path``."""

        history: list[dict[str, Any]] = []
        for version in self.list_versions(path):
            ledger = self.ledger_for(path, version)
            snapshot = ledger.snapshot()
            records = snapshot.get("records", {})
            confirmed = [
                int(seq)
                for seq, entry in records.items()
                if entry.get("status") == STATUS_CONFIRMED
            ]
            history.append(
                {
                    "path": snapshot.get("path", path),
                    "version": version,
                    "published": bool(snapshot.get("published")),
                    "updated_at": snapshot.get("updated_at"),
                    "record_count": len(records),
                    "confirmed_seqs": sorted(confirmed),
                    "ledger_file": str(ledger.file_path),
                }
            )
        return history


class InMemoryCSVTable:
    """Demo/test business sink with range-identity idempotency.

    Repeated ingestion of the same ``(version, start, end)`` record updates
    one stored row instead of appending a duplicate; ``ingest_count`` keeps
    the delivery attempts observable.
    """

    def __init__(self) -> None:
        self._rows: dict[tuple[str, int, int], dict[str, Any]] = {}
        self._order: list[tuple[str, int, int]] = []
        self.ingest_calls = 0

    def ingest(self, record: Record) -> None:
        self.ingest_calls += 1
        key = record.identity
        if key not in self._rows:
            self._rows[key] = {
                "seq": record.seq,
                "version": record.version,
                "start": record.start,
                "end": record.end,
                "interval_start": record.interval_start,
                "interval_end": record.interval_end,
                "fields": list(record.fields),
                "ingest_count": 0,
            }
            self._order.append(key)
        self._rows[key]["ingest_count"] += 1

    def rows(self) -> list[dict[str, Any]]:
        return [self._rows[key] for key in self._order]

    def __len__(self) -> int:
        return len(self._order)


class ResumableCSVImporter:
    """Concurrent byte-range CSV receiver with ordered, ledger-backed confirm.

    Parameters
    ----------
    path:
        Source CSV path understood by the fsspec filesystem.
    state_dir:
        Directory for the versioned receipt ledgers (required unless
        ``ledger`` is supplied).
    version:
        Partition version number of the source path.  Recovery only reuses
        evidence stored under this exact version.
    fs:
        Optional fsspec filesystem; a :class:`RecordingFileSystem` is accepted
        and its recorder is used for the read-range audit.
    chunk_size:
        Byte width of each concurrent range interval.
    max_workers:
        Thread pool size for range fetches.
    ledger:
        Optional prebuilt :class:`ReceiptLedger` (overrides state_dir/version).
    recorder:
        Optional :class:`ReadRangeRecorder` used when a plain fs is wrapped.
    encoding:
        CSV text encoding (whole records are decoded, so split multibyte
        sequences across chunks are handled).
    """

    def __init__(
        self,
        path: str,
        *,
        state_dir: str | os.PathLike[str] | None = None,
        version: str = "default",
        fs: Any | None = None,
        chunk_size: int = 64 * 1024,
        max_workers: int = 4,
        ledger: ReceiptLedger | None = None,
        recorder: ReadRangeRecorder | None = None,
        encoding: str = "utf-8",
    ) -> None:
        self.path = str(path)
        self.version = str(version)
        self.encoding = encoding
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        self.chunk_size = int(chunk_size)
        self.max_workers = max(1, int(max_workers))

        if isinstance(fs, RecordingFileSystem):
            self.fs = fs
            self.recorder = fs.recorder
        else:
            self.recorder = recorder or ReadRangeRecorder()
            self.fs = RecordingFileSystem(_resolve_fs(self.path, fs), self.recorder)

        if ledger is not None:
            self.ledger = ledger
        else:
            if state_dir is None:
                raise ValueError("state_dir or ledger must be provided")
            self.ledger = LedgerStore(state_dir).ledger_for(self.path, self.version)

    def run(
        self,
        sink: RecordSink,
        *,
        before_confirm: Callable[[Record], None] | None = None,
        stop_event: threading.Event | None = None,
    ) -> ImportReport:
        """Fetch all intervals concurrently and receive records in order.

        Already confirmed records in the version ledger are re-framed and
        range-checked but not re-ingested.  Unconfirmed records are ingested
        (sink should be idempotent on ``record.identity``) and then confirmed
        one by one in true order.  A :class:`ReceptionStopped` raised by
        ``before_confirm`` or a set ``stop_event`` ends the run cleanly before
        that record is confirmed.
        """

        size = _file_size(self.fs, self.path)
        intervals = plan_intervals(size, self.chunk_size)
        report = ImportReport(
            path=self.path,
            version=self.version,
            size=size,
            intervals=intervals,
            records=[],
            delivered_seqs=[],
            confirmed_seqs=[],
            skipped_confirmed_seqs=[],
            read_ranges=list(self.recorder.reads),
        )
        framer = CSVRecordFramer()
        seq = 0
        executor = ThreadPoolExecutor(
            max_workers=self.max_workers,
            thread_name_prefix="csv-range-fetch",
        )
        try:
            futures = [
                executor.submit(self._read_interval, interval) for interval in intervals
            ]
            next_index = 0
            while next_index < len(intervals):
                interval_start, _interval_end = intervals[next_index]
                chunk = futures[next_index].result()
                spans = framer.feed(chunk, interval_start)
                for span in spans:
                    seq = self._accept_span(
                        span,
                        seq,
                        intervals,
                        sink,
                        before_confirm,
                        stop_event,
                        report,
                    )
                next_index += 1
            for span in framer.finish():
                seq = self._accept_span(
                    span,
                    seq,
                    intervals,
                    sink,
                    before_confirm,
                    stop_event,
                    report,
                )
        except ReceptionStopped as exc:
            report.stopped = True
            report.stop_reason = str(exc)
        finally:
            executor.shutdown(wait=True, cancel_futures=True)
        report.read_ranges = list(self.recorder.reads)
        return report

    def _read_interval(self, interval: tuple[int, int]) -> bytes:
        start, end = interval
        return self.fs.cat_file(self.path, start=start, end=end)

    def _make_record(
        self,
        span: FramedSpan,
        seq: int,
        intervals: list[tuple[int, int]],
    ) -> Record:
        interval_start, interval_end = owner_interval(intervals, span.start)
        fields = parse_record_fields(span.raw, self.encoding)
        return Record(
            seq=seq,
            start=span.start,
            end=span.end,
            interval_start=interval_start,
            interval_end=interval_end,
            raw=span.raw,
            fields=fields,
            version=self.version,
            encoding=self.encoding,
        )

    def _accept_span(
        self,
        span: FramedSpan,
        seq: int,
        intervals: list[tuple[int, int]],
        sink: RecordSink,
        before_confirm: Callable[[Record], None] | None,
        stop_event: threading.Event | None,
        report: ImportReport,
    ) -> int:
        record = self._make_record(span, seq, intervals)
        report.records.append(record)
        self.ledger.register(record)

        if self.ledger.is_confirmed(record.seq):
            report.skipped_confirmed_seqs.append(record.seq)
            return seq + 1

        sink.ingest(record)
        report.delivered_seqs.append(record.seq)

        if stop_event is not None and stop_event.is_set():
            raise ReceptionStopped(f"stop_event set at seq={record.seq} before confirm")
        if before_confirm is not None:
            before_confirm(record)

        self.ledger.confirm(record)
        report.confirmed_seqs.append(record.seq)
        return seq + 1


def import_csv_resumable(
    path: str,
    sink: RecordSink,
    *,
    state_dir: str | os.PathLike[str],
    version: str = "default",
    **kwargs: Any,
) -> ImportReport:
    """Convenience wrapper around :class:`ResumableCSVImporter.run`."""

    return ResumableCSVImporter(
        path,
        state_dir=state_dir,
        version=version,
        **kwargs,
    ).run(sink)
