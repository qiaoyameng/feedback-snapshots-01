"""Resumable, auditable recovery for regional daily reports in an object store.

The scenario this module solves (also encoded in
``gcsfs/tests/test_daily_report_recovery.py``) uses three anonymized names:

* ``E`` -- a real, zero-byte report object. An empty object is a valid
  zero-row delivery; it must never be classified as missing or as a
  directory marker.
* ``P`` -- a prefix returned together with the first paginated page. A later
  page lists the report ``R`` whose key lives under ``P``. The prefix is the
  discovery path that explains how ``R`` was found.
* ``R`` -- the report inside ``P``. Its identity is ``(name, generation)``;
  the same queried generation is published (opened and recorded) exactly once
  even if repeated listings and a scope change observe it again.
* The ``P`` marker -- a zero-byte object whose key is the prefix string ``P``
  itself. A flat rescan (no delimiter) returns it as an object entry. It is a
  directory placeholder, never a daily report, and its presence must not be
  read as proof that every child of ``P`` has been collected.

A :class:`RecoveryRunner` walks paginated scopes through a small
:class:`ObjectStore` protocol. Every page credential (opaque continuation
token) and every confirmed coverage is kept in a :class:`Checkpoint` that can
be serialized to JSON. After a disconnect the checkpoint allows the old page
credential to be replayed; only coverages backed by real, verified report
objects advance recovery. A retry fetches only pages/ranges that are not yet
confirmed and the resulting :class:`RecoveryReport` lists the objects actually
opened, their generations/versions and every valid coverage.
"""

from __future__ import annotations

import base64
import json
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

TOKEN_PREFIX = "drt1-"
STATUS_RUNNING = "running"
STATUS_INTERRUPTED = "interrupted"
STATUS_COMPLETE = "complete"

OUTCOME_ZERO_ROW = "zero_row_delivery"
OUTCOME_ROWS = "rows_delivered"
MARKER_REASON_TRAILING_SLASH = "object key ends with '/' (directory placeholder)"
MARKER_REASON_PREFIX_MATCH = "zero-byte object shares a listed prefix name"


class ScopeMode(str, Enum):
    HIERARCHICAL = "hierarchical"
    FLAT = "flat"

    @property
    def delimiter(self) -> str | None:
        return "/" if self is ScopeMode.HIERARCHICAL else None


class RecoveryStoreError(Exception):
    """Base class for backend failures that may interrupt a recovery run."""


@dataclass(frozen=True)
class QueryScope:
    """A paginated query scope.

    ``delimiter`` is ``"/"`` for a hierarchical listing and ``None`` for a
    flat rescan. ``page_size`` bounds the number of entries per page.
    """

    prefix: str = ""
    delimiter: str | None = "/"
    page_size: int = 2

    @property
    def mode(self) -> ScopeMode:
        return ScopeMode.FLAT if self.delimiter is None else ScopeMode.HIERARCHICAL

    @property
    def key(self) -> str:
        return f"{self.mode.value}:{self.prefix!r}:{self.page_size}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "prefix": self.prefix,
            "delimiter": self.delimiter,
            "page_size": self.page_size,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> QueryScope:
        return cls(
            prefix=data.get("prefix", ""),
            delimiter=data.get("delimiter", "/"),
            page_size=int(data.get("page_size", 2)),
        )


@dataclass(frozen=True)
class ReportObject:
    """An object entry as returned by a listing page."""

    name: str
    generation: int
    size: int
    etag: str | None = None

    def release_key(self) -> str:
        return f"{self.name}#{self.generation}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReportObject:
        return cls(
            name=data["name"],
            generation=int(data["generation"]),
            size=int(data.get("size", 0)),
            etag=data.get("etag"),
        )


@dataclass
class ListPage:
    """One page of a paginated listing."""

    scope: QueryScope
    page_index: int
    credential: str | None
    next_credential: str | None
    objects: list[ReportObject] = field(default_factory=list)
    prefixes: list[str] = field(default_factory=list)


@runtime_checkable
class ObjectStore(Protocol):
    """Minimal object-store surface required by the recovery tool."""

    def list_page(self, scope: QueryScope, credential: str | None) -> ListPage:
        """Return one page.

        ``credential`` is ``None`` for the first page of ``scope``. A non-None
        credential is an opaque page credential previously issued by the
        store and is self-contained: replaying it resumes that credential's
        original query even if the caller passes a different ``scope``.
        """

    def read_object(self, obj: ReportObject) -> bytes:
        """Open and return the exact ``(name, generation)`` object bytes."""


def encode_page_credential(cursor: dict[str, Any]) -> str:
    raw = json.dumps(cursor, sort_keys=True, separators=(",", ":")).encode()
    encoded = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    return TOKEN_PREFIX + encoded


def decode_page_credential(credential: str) -> dict[str, Any]:
    if not credential.startswith(TOKEN_PREFIX):
        raise RecoveryStoreError(f"Unrecognized page credential: {credential!r}")
    payload = credential[len(TOKEN_PREFIX) :]
    padding = "=" * (-len(payload) % 4)
    raw = base64.urlsafe_b64decode(payload + padding)
    return json.loads(raw.decode())


@dataclass
class StoredVersion:
    generation: int
    data: bytes
    etag: str | None = None


class InMemoryReportStore:
    """Deterministic in-memory object store used by tests and the demo.

    The listing engine is key-ordered and paginates a merged entry stream of
    object keys and collapsed common prefixes. In hierarchical mode
    (``delimiter="/"``) a zero-byte marker object whose key is exactly a
    collapsed prefix is represented by that prefix entry (the same ``P`` the
    hierarchical walk reports); in flat mode (``delimiter=None``) every key,
    including the ``P/`` marker, is returned as an object entry.
    """

    def __init__(
        self,
        objects: dict[str, list[StoredVersion] | StoredVersion] | None = None,
        *,
        fault_list_calls: dict[int, BaseException] | None = None,
    ) -> None:
        self._versions: dict[str, list[StoredVersion]] = {}
        for name, versions in (objects or {}).items():
            if isinstance(versions, StoredVersion):
                versions = [versions]
            self._versions[name] = sorted(versions, key=lambda v: v.generation)
        self.fault_list_calls = dict(fault_list_calls or {})
        self.list_calls: list[dict[str, Any]] = []
        self.open_log: list[dict[str, Any]] = []
        self._list_call_count = 0

    def put(
        self, name: str, data: bytes, generation: int, etag: str | None = None
    ) -> None:
        self._versions.setdefault(name, []).append(
            StoredVersion(generation=generation, data=data, etag=etag)
        )
        self._versions[name].sort(key=lambda v: v.generation)

    def latest(self, name: str) -> ReportObject:
        version = self._versions[name][-1]
        return ReportObject(
            name=name,
            generation=version.generation,
            size=len(version.data),
            etag=version.etag,
        )

    @property
    def list_call_count(self) -> int:
        return self._list_call_count

    def _entry_stream(
        self, prefix: str, delimiter: str | None
    ) -> list[tuple[str, str, str, int | None]]:
        entries: list[tuple[str, str, str, int | None]] = []
        seen_prefixes: set[str] = set()
        for name in sorted(self._versions):
            if not name.startswith(prefix):
                continue
            version = self._versions[name][-1]
            if delimiter is None:
                entries.append((name, "object", name, version.generation))
                continue
            remainder = name[len(prefix) :]
            slash_at = remainder.find(delimiter)
            if slash_at == -1:
                entries.append((name, "object", name, version.generation))
                continue
            common_prefix = prefix + remainder[: slash_at + 1]
            if common_prefix not in seen_prefixes:
                seen_prefixes.add(common_prefix)
                entries.append((common_prefix, "prefix", common_prefix, None))
            if name != common_prefix:
                entries.append((name, "object", name, version.generation))
        entries.sort(key=lambda entry: entry[0])
        return entries

    def list_page(self, scope: QueryScope, credential: str | None) -> ListPage:
        self._list_call_count += 1
        call_number = self._list_call_count
        self.list_calls.append(
            {
                "call": call_number,
                "scope": scope.to_dict(),
                "credential": credential,
            }
        )
        fault = self.fault_list_calls.get(call_number)
        if fault is not None:
            raise fault

        if credential is None:
            cursor = {
                "p": scope.prefix,
                "d": scope.delimiter,
                "ps": scope.page_size,
                "off": 0,
                "pi": 0,
            }
        else:
            cursor = decode_page_credential(credential)

        prefix = cursor["p"]
        delimiter = cursor["d"]
        page_size = int(cursor["ps"])
        offset = int(cursor["off"])
        page_index = int(cursor.get("pi", 0))
        stream = self._entry_stream(prefix, delimiter)
        page_entries = stream[offset : offset + page_size]

        objects: list[ReportObject] = []
        prefixes: list[str] = []
        for _sort_key, kind, value, generation in page_entries:
            if kind == "prefix":
                prefixes.append(value)
            else:
                version = self._versions[value][-1]
                objects.append(
                    ReportObject(
                        name=value,
                        generation=int(generation or version.generation),
                        size=len(version.data),
                        etag=version.etag,
                    )
                )

        next_credential = None
        next_offset = offset + len(page_entries)
        if next_offset < len(stream):
            next_credential = encode_page_credential(
                {
                    "p": prefix,
                    "d": delimiter,
                    "ps": page_size,
                    "off": next_offset,
                    "pi": page_index + 1,
                }
            )

        return ListPage(
            scope=scope,
            page_index=page_index,
            credential=credential,
            next_credential=next_credential,
            objects=objects,
            prefixes=prefixes,
        )

    def read_object(self, obj: ReportObject) -> bytes:
        versions = self._versions.get(obj.name, [])
        match = [v for v in versions if v.generation == obj.generation]
        if not match:
            raise RecoveryStoreError(
                f"No generation {obj.generation} for object {obj.name!r}"
            )
        data = match[0].data
        self.open_log.append(
            {
                "name": obj.name,
                "generation": obj.generation,
                "bytes": len(data),
            }
        )
        return data


def is_directory_marker(obj: ReportObject, page_prefixes: list[str]) -> str | None:
    """Return the marker reason when ``obj`` is a directory placeholder.

    A zero-byte object is only a marker when its key has directory shape:
    it ends with ``/`` or its key exactly matches a prefix returned by the
    listing. A ordinary zero-byte report such as ``E.csv`` is not a marker.
    """

    if obj.size != 0:
        return None
    if obj.name.endswith("/"):
        return MARKER_REASON_TRAILING_SLASH
    if obj.name in page_prefixes:
        return MARKER_REASON_PREFIX_MATCH
    return None


def parse_daily_report(data: bytes, *, has_header: bool = True) -> dict[str, Any]:
    """Parse report bytes into row counts.

    Zero bytes (or whitespace-only content) is a zero-row delivery. The parser
    is intentionally small: regional daily reports are CSV-like text.
    """

    if not data or not data.strip():
        return {"zero_row": True, "header": None, "row_count": 0, "rows": []}

    text = data.decode("utf-8")
    lines = [line for line in text.splitlines() if line.strip()]
    header = lines[0] if has_header else None
    data_lines = lines[1:] if has_header else lines
    rows = [line.split(",") for line in data_lines]
    return {
        "zero_row": len(rows) == 0,
        "header": header,
        "row_count": len(rows),
        "rows": rows,
    }


@dataclass
class OpenRecord:
    """One actual object open (GET) performed by the recovery tool."""

    name: str
    generation: int
    size: int
    bytes_read: int
    row_count: int
    zero_row: bool
    outcome: str
    coverage_id: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> OpenRecord:
        return cls(**{k: data[k] for k in cls.__dataclass_fields__})


@dataclass
class ReleaseRecord:
    """A report published once for its observable ``(name, generation)``."""

    name: str
    generation: int
    size: int
    row_count: int
    zero_row: bool
    outcome: str
    coverage_id: str
    discovery_path: list[str]

    @property
    def release_key(self) -> str:
        return f"{self.name}#{self.generation}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReleaseRecord:
        return cls(**{k: data[k] for k in cls.__dataclass_fields__})


@dataclass
class MarkerRecord:
    """A directory marker / placeholder that must not be treated as a report."""

    name: str
    generation: int
    size: int
    reason: str
    coverage_id: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MarkerRecord:
        return cls(**{k: data[k] for k in cls.__dataclass_fields__})


@dataclass
class CoverageRecord:
    """One confirmed page coverage: the exact scope, credential and entries."""

    coverage_id: str
    scope_key: str
    prefix: str
    delimiter: str | None
    page_index: int
    credential_used: str | None
    next_credential: str | None
    objects: list[dict[str, Any]]
    prefixes: list[str]
    real_objects: list[dict[str, Any]]
    markers: list[dict[str, Any]]
    newly_verified: list[str]
    advances_recovery: bool
    kind: str
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CoverageRecord:
        return cls(**{k: data[k] for k in cls.__dataclass_fields__})


@dataclass
class PendingWalk:
    """A page chain that still needs draining after an interruption."""

    scope: dict[str, Any]
    credential: str | None
    page_index: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PendingWalk:
        return cls(
            scope=data["scope"],
            credential=data.get("credential"),
            page_index=int(data.get("page_index", 0)),
        )


@dataclass
class Checkpoint:
    """Serializable recovery ledger: credentials, coverages and releases."""

    run_id: str
    root_prefix: str
    status: str = STATUS_RUNNING
    coverages: list[CoverageRecord] = field(default_factory=list)
    opens: list[OpenRecord] = field(default_factory=list)
    releases: list[ReleaseRecord] = field(default_factory=list)
    markers: list[MarkerRecord] = field(default_factory=list)
    prefixes_seen: dict[str, dict[str, Any]] = field(default_factory=dict)
    completed_scopes: list[str] = field(default_factory=list)
    pending: list[PendingWalk] = field(default_factory=list)
    interrupt_error: str | None = None
    coverage_seq: int = 0

    def new_coverage_id(self) -> str:
        self.coverage_seq += 1
        return f"C{self.coverage_seq:03d}"

    def release_keys(self) -> set[str]:
        return {release.release_key for release in self.releases}

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "root_prefix": self.root_prefix,
            "status": self.status,
            "coverages": [c.to_dict() for c in self.coverages],
            "opens": [o.to_dict() for o in self.opens],
            "releases": [r.to_dict() for r in self.releases],
            "markers": [m.to_dict() for m in self.markers],
            "prefixes_seen": self.prefixes_seen,
            "completed_scopes": self.completed_scopes,
            "pending": [p.to_dict() for p in self.pending],
            "interrupt_error": self.interrupt_error,
            "coverage_seq": self.coverage_seq,
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Checkpoint:
        return cls(
            run_id=data["run_id"],
            root_prefix=data.get("root_prefix", ""),
            status=data.get("status", STATUS_RUNNING),
            coverages=[CoverageRecord.from_dict(c) for c in data.get("coverages", [])],
            opens=[OpenRecord.from_dict(o) for o in data.get("opens", [])],
            releases=[ReleaseRecord.from_dict(r) for r in data.get("releases", [])],
            markers=[MarkerRecord.from_dict(m) for m in data.get("markers", [])],
            prefixes_seen=dict(data.get("prefixes_seen", {})),
            completed_scopes=list(data.get("completed_scopes", [])),
            pending=[PendingWalk.from_dict(p) for p in data.get("pending", [])],
            interrupt_error=data.get("interrupt_error"),
            coverage_seq=int(data.get("coverage_seq", 0)),
        )

    def save(self, path: str | Path) -> None:
        path = Path(path)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(self.to_json(), encoding="utf-8")
        tmp.replace(path)

    @classmethod
    def load(cls, path: str | Path) -> Checkpoint:
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))


@dataclass
class RecoveryReport:
    """Audit output of a recovery run."""

    status: str
    run_id: str
    root_prefix: str
    opened_objects: list[OpenRecord]
    versions: dict[str, list[int]]
    deliveries: list[ReleaseRecord]
    directory_markers: list[MarkerRecord]
    coverages: list[CoverageRecord]
    discovery_paths: list[dict[str, Any]]
    warnings: list[str]
    completeness: dict[str, dict[str, Any]]
    interrupt_error: str | None = None
    checkpoint: Checkpoint | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "run_id": self.run_id,
            "root_prefix": self.root_prefix,
            "opened_objects": [o.to_dict() for o in self.opened_objects],
            "versions": self.versions,
            "deliveries": [d.to_dict() for d in self.deliveries],
            "directory_markers": [m.to_dict() for m in self.directory_markers],
            "coverages": [c.to_dict() for c in self.coverages],
            "discovery_paths": self.discovery_paths,
            "warnings": self.warnings,
            "completeness": self.completeness,
            "interrupt_error": self.interrupt_error,
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    def render_text(self) -> str:
        lines = [
            f"Recovery {self.run_id}: status={self.status}",
            f"Root prefix: {self.root_prefix!r}",
            f"Opened objects ({len(self.opened_objects)}):",
        ]
        for opened in self.opened_objects:
            lines.append(
                f"  - {opened.name}#{opened.generation} "
                f"size={opened.size} bytes_read={opened.bytes_read} "
                f"rows={opened.row_count} outcome={opened.outcome} "
                f"coverage={opened.coverage_id}"
            )
        lines.append(f"Releases ({len(self.deliveries)}):")
        for release in self.deliveries:
            lines.append(
                f"  - {release.release_key} rows={release.row_count} "
                f"path={' -> '.join(release.discovery_path)}"
            )
        lines.append(f"Directory markers excluded ({len(self.directory_markers)}):")
        for marker in self.directory_markers:
            lines.append(
                f"  - {marker.name}#{marker.generation} "
                f"reason={marker.reason} coverage={marker.coverage_id}"
            )
        lines.append(f"Valid coverages ({len(self.coverages)}):")
        for coverage in self.coverages:
            lines.append(
                f"  - {coverage.coverage_id} scope={coverage.scope_key} "
                f"page={coverage.page_index} kind={coverage.kind} "
                f"advances={coverage.advances_recovery} "
                f"objects={[o['name'] for o in coverage.real_objects]} "
                f"markers={[m['name'] for m in coverage.markers]}"
            )
        for warning in self.warnings:
            lines.append(f"WARNING: {warning}")
        return "\n".join(lines)


class RecoveryRunner:
    """Drives paginated walks and maintains the recovery ledger."""

    def __init__(self, store: ObjectStore, *, has_header: bool = True) -> None:
        self.store = store
        self.has_header = has_header

    def _persist(self, checkpoint: Checkpoint, path: str | Path | None) -> None:
        if path is not None:
            checkpoint.save(path)

    def _discovery_path(self, obj: ReportObject, checkpoint: Checkpoint) -> list[str]:
        candidates = [
            prefix
            for prefix in checkpoint.prefixes_seen
            if prefix.endswith("/") and obj.name.startswith(prefix)
        ]
        prefix = max(candidates, key=len) if candidates else None
        path: list[str] = []
        if prefix is None:
            path.append(f"scope:{checkpoint.root_prefix or '/'}")
        else:
            info = checkpoint.prefixes_seen[prefix]
            path.append(f"prefix:{prefix}")
            path.append(f"seen@{info['coverage_id']}/page{info['page_index']}")
        path.append(f"object:{obj.name}#{obj.generation}")
        return path

    def _process_page(
        self,
        page: ListPage,
        checkpoint: Checkpoint,
        path: str | Path | None,
    ) -> CoverageRecord:
        coverage_id = checkpoint.new_coverage_id()
        for prefix in page.prefixes:
            checkpoint.prefixes_seen.setdefault(
                prefix,
                {
                    "coverage_id": coverage_id,
                    "page_index": page.page_index,
                    "scope_key": page.scope.key,
                },
            )

        existing_releases = checkpoint.release_keys()
        real_objects: list[ReportObject] = []
        marker_dicts: list[dict[str, Any]] = []
        marker_keys: set[str] = set()
        newly_verified: list[str] = []

        for obj in page.objects:
            marker_reason = is_directory_marker(obj, page.prefixes)
            if marker_reason is not None:
                marker_dict = {
                    "name": obj.name,
                    "generation": obj.generation,
                    "size": obj.size,
                    "reason": marker_reason,
                    "coverage_id": coverage_id,
                }
                marker_dicts.append(marker_dict)
                marker_key = f"{obj.name}#{obj.generation}"
                if marker_key not in marker_keys and not any(
                    m.name == obj.name and m.generation == obj.generation
                    for m in checkpoint.markers
                ):
                    checkpoint.markers.append(
                        MarkerRecord(
                            name=obj.name,
                            generation=obj.generation,
                            size=obj.size,
                            reason=marker_reason,
                            coverage_id=coverage_id,
                        )
                    )
                marker_keys.add(marker_key)
                continue

            real_objects.append(obj)
            release_key = obj.release_key()
            if release_key in existing_releases:
                continue

            data = self.store.read_object(obj)
            parsed = parse_daily_report(data, has_header=self.has_header)
            outcome = OUTCOME_ZERO_ROW if parsed["zero_row"] else OUTCOME_ROWS
            opened = OpenRecord(
                name=obj.name,
                generation=obj.generation,
                size=obj.size,
                bytes_read=len(data),
                row_count=parsed["row_count"],
                zero_row=parsed["zero_row"],
                outcome=outcome,
                coverage_id=coverage_id,
            )
            checkpoint.opens.append(opened)
            discovery_path = self._discovery_path(obj, checkpoint)
            release = ReleaseRecord(
                name=obj.name,
                generation=obj.generation,
                size=obj.size,
                row_count=parsed["row_count"],
                zero_row=parsed["zero_row"],
                outcome=outcome,
                coverage_id=coverage_id,
                discovery_path=discovery_path,
            )
            checkpoint.releases.append(release)
            existing_releases.add(release_key)
            newly_verified.append(release_key)

        if real_objects and marker_dicts:
            kind = "mixed"
        elif marker_dicts:
            kind = "directory_marker"
        elif page.prefixes and not real_objects:
            kind = "prefix_only"
        elif real_objects:
            kind = "real_objects"
        else:
            kind = "empty"

        advances = bool(newly_verified) or (
            bool(real_objects)
            and all(
                obj.release_key() in checkpoint.release_keys() for obj in real_objects
            )
        )
        note = ""
        if marker_dicts and not real_objects:
            note = (
                "Directory marker/prefix coverage is not a daily report and "
                "does not establish child completeness."
            )

        coverage = CoverageRecord(
            coverage_id=coverage_id,
            scope_key=page.scope.key,
            prefix=page.scope.prefix,
            delimiter=page.scope.delimiter,
            page_index=page.page_index,
            credential_used=page.credential,
            next_credential=page.next_credential,
            objects=[obj.to_dict() for obj in page.objects],
            prefixes=list(page.prefixes),
            real_objects=[obj.to_dict() for obj in real_objects],
            markers=marker_dicts,
            newly_verified=newly_verified,
            advances_recovery=advances,
            kind=kind,
            note=note,
        )
        checkpoint.coverages.append(coverage)
        self._persist(checkpoint, path)
        return coverage

    def walk(
        self,
        scope: QueryScope,
        credential: str | None,
        checkpoint: Checkpoint,
        path: str | Path | None,
    ) -> None:
        """Drain one page chain, persisting the in-flight credential.

        A transport failure leaves the current credential in
        ``checkpoint.pending`` so a retry can replay the exact page that was
        interrupted. Already processed pages are never fetched again because
        the chain advances through opaque credentials.
        """

        current_credential = credential
        page_index = 0
        while True:
            checkpoint.pending = [
                PendingWalk(
                    scope=scope.to_dict(),
                    credential=current_credential,
                    page_index=page_index,
                )
            ]
            self._persist(checkpoint, path)

            page = self.store.list_page(scope, current_credential)

            checkpoint.pending = []
            self._process_page(page, checkpoint, path)

            if page.next_credential is None:
                if scope.key not in checkpoint.completed_scopes:
                    checkpoint.completed_scopes.append(scope.key)
                return
            current_credential = page.next_credential
            page_index += 1

    def build_report(self, checkpoint: Checkpoint) -> RecoveryReport:
        versions: dict[str, list[int]] = {}
        for release in checkpoint.releases:
            versions.setdefault(release.name, []).append(release.generation)
        for opened in checkpoint.opens:
            versions.setdefault(opened.name, [])
            if opened.generation not in versions[opened.name]:
                versions[opened.name].append(opened.generation)
        for marker in checkpoint.markers:
            versions.setdefault(marker.name, [])
            if marker.generation not in versions[marker.name]:
                versions[marker.name].append(marker.generation)
        for generations in versions.values():
            generations.sort()

        discovery_paths = [
            {
                "name": release.name,
                "generation": release.generation,
                "coverage_id": release.coverage_id,
                "path": release.discovery_path,
            }
            for release in checkpoint.releases
        ]

        warnings: list[str] = []
        for marker in checkpoint.markers:
            warnings.append(
                f"Directory marker {marker.name!r} ({marker.reason}) is not a "
                "daily report; it cannot be counted as a delivered report or "
                "as proof that its prefix is fully collected."
            )
        marker_only_coverages = [
            coverage.coverage_id
            for coverage in checkpoint.coverages
            if coverage.kind == "directory_marker" and not coverage.newly_verified
        ]
        if marker_only_coverages:
            warnings.append(
                "Coverage(s) "
                + ", ".join(marker_only_coverages)
                + " contain only directory markers; recovery advances only "
                "through real object coverage."
            )

        completeness: dict[str, dict[str, Any]] = {}
        all_prefixes: dict[str, dict[str, Any]] = dict(checkpoint.prefixes_seen)
        for marker in checkpoint.markers:
            if marker.name.endswith("/"):
                all_prefixes.setdefault(
                    marker.name,
                    {
                        "coverage_id": marker.coverage_id,
                        "page_index": None,
                        "scope_key": "flat-marker-entry",
                    },
                )

        report_names_by_prefix: dict[str, list[str]] = {}
        for release in checkpoint.releases:
            for prefix in all_prefixes:
                if prefix.endswith("/") and release.name.startswith(prefix):
                    report_names_by_prefix.setdefault(prefix, []).append(
                        release.release_key
                    )
        for prefix, info in all_prefixes.items():
            reports = sorted(set(report_names_by_prefix.get(prefix, [])))
            marker_here = sorted(
                {
                    marker.name
                    for marker in checkpoint.markers
                    if marker.name == prefix or marker.name.startswith(prefix)
                }
            )
            chain_exhausted = any(
                coverage.next_credential is None
                and (
                    prefix in coverage.prefixes
                    or any(
                        obj["name"].startswith(prefix) for obj in coverage.real_objects
                    )
                )
                for coverage in checkpoint.coverages
            )
            if reports and chain_exhausted:
                state = "confirmed_by_real_coverage"
            elif reports:
                state = "reports_seen_pagination_incomplete"
            elif marker_here:
                state = "marker_only_completeness_not_inferred"
                warnings.append(
                    f"Prefix {prefix!r} is evidenced only by a directory "
                    "marker; its presence does not establish that all child "
                    "reports are collected."
                )
            else:
                state = "prefix_seen_children_unknown"
                warnings.append(
                    f"Prefix {prefix!r} was listed but no real report coverage "
                    "under it was confirmed; child completeness is unknown."
                )
            completeness[prefix] = {
                "state": state,
                "reports": reports,
                "directory_markers": marker_here,
                "chain_exhausted": chain_exhausted,
                "first_seen_coverage": info["coverage_id"],
            }

        return RecoveryReport(
            status=checkpoint.status,
            run_id=checkpoint.run_id,
            root_prefix=checkpoint.root_prefix,
            opened_objects=list(checkpoint.opens),
            versions=versions,
            deliveries=list(checkpoint.releases),
            directory_markers=list(checkpoint.markers),
            coverages=list(checkpoint.coverages),
            discovery_paths=discovery_paths,
            warnings=warnings,
            completeness=completeness,
            interrupt_error=checkpoint.interrupt_error,
            checkpoint=checkpoint,
        )


def _coerce_checkpoint(
    checkpoint: Checkpoint | dict[str, Any] | str | Path | None,
    checkpoint_path: str | Path | None,
    root_prefix: str,
    run_id: str | None,
) -> Checkpoint:
    if isinstance(checkpoint, Checkpoint):
        return checkpoint
    if isinstance(checkpoint, dict):
        return Checkpoint.from_dict(checkpoint)
    if checkpoint is not None:
        return Checkpoint.load(checkpoint)
    if checkpoint_path is not None and Path(checkpoint_path).exists():
        return Checkpoint.load(checkpoint_path)
    import uuid

    return Checkpoint(
        run_id=run_id or f"daily-recovery-{uuid.uuid4().hex[:8]}",
        root_prefix=root_prefix,
    )


def run_recovery(
    store: ObjectStore,
    root_prefix: str = "",
    *,
    mode: ScopeMode | str = ScopeMode.HIERARCHICAL,
    page_size: int = 2,
    checkpoint: Checkpoint | dict[str, Any] | str | Path | None = None,
    checkpoint_path: str | Path | None = None,
    new_scope: QueryScope | None = None,
    run_id: str | None = None,
    has_header: bool = True,
) -> RecoveryReport:
    """Run (or resume) the daily-report recovery.

    A fresh run walks the scope described by ``root_prefix``/``mode``. When a
    checkpoint with pending page credentials is supplied, those chains are
    drained first (old credentials remain replayable). ``new_scope`` adds a
    further walk -- typically a flat rescan after the query scope changed.

    Transport errors interrupt the run, persist the checkpoint and return a
    report with ``status="interrupted"``; call again with the same checkpoint
    (or ``checkpoint_path``) to fill only the unconfirmed ranges.
    """

    if isinstance(mode, str):
        mode = ScopeMode(mode)
    ledger = _coerce_checkpoint(checkpoint, checkpoint_path, root_prefix, run_id)
    runner = RecoveryRunner(store, has_header=has_header)

    try:
        if ledger.pending:
            pending = list(ledger.pending)
            ledger.pending = []
            for walk in pending:
                scope = QueryScope.from_dict(walk.scope)
                runner.walk(scope, walk.credential, ledger, checkpoint_path)
        else:
            initial_scope = QueryScope(
                prefix=root_prefix,
                delimiter=mode.delimiter,
                page_size=page_size,
            )
            runner.walk(initial_scope, None, ledger, checkpoint_path)

        if new_scope is not None:
            runner.walk(new_scope, None, ledger, checkpoint_path)

        ledger.status = STATUS_COMPLETE
        ledger.interrupt_error = None
        runner._persist(ledger, checkpoint_path)
    except (OSError, RecoveryStoreError) as exc:
        ledger.status = STATUS_INTERRUPTED
        ledger.interrupt_error = f"{type(exc).__name__}: {exc}"
        runner._persist(ledger, checkpoint_path)

    return runner.build_report(ledger)


ROOT_PREFIX = "region-daily/"
E_KEY = ROOT_PREFIX + "E.csv"
P_PREFIX = ROOT_PREFIX + "P/"
P_MARKER_KEY = P_PREFIX
R_KEY = P_PREFIX + "R-2026-12-11.csv"

E_GENERATION = 1001
P_MARKER_GENERATION = 2001
R_GENERATION = 2002

R_CONTENT = (
    b"date,region,report,rows\n2026-12-11,P-east,daily,42\n2026-12-11,P-west,daily,17\n"
)


@dataclass
class CanonicalScenario:
    """The scripted E/P/R repository plus the expected labels."""

    store: InMemoryReportStore
    root_prefix: str
    e_key: str
    p_prefix: str
    p_marker_key: str
    r_key: str
    e_generation: int
    p_marker_generation: int
    r_generation: int
    r_content: bytes
    fault_call: int = 2


def build_canonical_scenario(*, fault_on_call: int | None = 2) -> CanonicalScenario:
    """Build the exact story repository.

    Hierarchical page size 2 yields page 1 = [E (zero-byte object), prefix P]
    with a credential for page 2 = [R]. The second listing call fails (the
    disconnect after the first page). A flat rescan with page size 1 walks
    [E], [P marker only], [R].
    """

    objects: dict[str, list[StoredVersion]] = {
        E_KEY: [StoredVersion(E_GENERATION, b"", etag="e-empty")],
        P_MARKER_KEY: [StoredVersion(P_MARKER_GENERATION, b"", etag="p-marker")],
        R_KEY: [StoredVersion(R_GENERATION, R_CONTENT, etag="r-report")],
    }
    faults = (
        {fault_on_call: ConnectionError("connection lost after the first page")}
        if fault_on_call is not None
        else None
    )
    store = InMemoryReportStore(objects, fault_list_calls=faults)
    return CanonicalScenario(
        store=store,
        root_prefix=ROOT_PREFIX,
        e_key=E_KEY,
        p_prefix=P_PREFIX,
        p_marker_key=P_MARKER_KEY,
        r_key=R_KEY,
        e_generation=E_GENERATION,
        p_marker_generation=P_MARKER_GENERATION,
        r_generation=R_GENERATION,
        r_content=R_CONTENT,
        fault_call=fault_on_call or 0,
    )


def run_canonical_demo(checkpoint_path: str | Path | None = None) -> RecoveryReport:
    """Execute the full first-run/interrupt/resume story and return the report."""

    import tempfile

    if checkpoint_path is None:
        checkpoint_path = Path(tempfile.mkdtemp(prefix="daily-recovery-")) / (
            "checkpoint.json"
        )
    scenario = build_canonical_scenario()
    first = run_recovery(
        scenario.store,
        scenario.root_prefix,
        mode=ScopeMode.HIERARCHICAL,
        page_size=2,
        checkpoint_path=checkpoint_path,
        run_id="canonical-epr",
    )
    if first.status != STATUS_INTERRUPTED:
        raise RuntimeError("Expected the first run to be interrupted")
    return run_recovery(
        scenario.store,
        checkpoint_path=checkpoint_path,
        new_scope=QueryScope(prefix=scenario.root_prefix, delimiter=None, page_size=1),
    )


def main(argv: list[str] | None = None) -> int:
    import argparse
    import sys

    parser = argparse.ArgumentParser(
        description="Resumable auditable recovery for regional daily reports."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    demo = subparsers.add_parser(
        "demo", help="Run the built-in E/P/R disconnect-and-resume scenario."
    )
    demo.add_argument("--checkpoint", default=None, help="Checkpoint JSON path.")
    demo.add_argument(
        "--text", action="store_true", help="Print the human-readable audit."
    )
    args = parser.parse_args(argv)

    if args.command == "demo":
        report = run_canonical_demo(args.checkpoint)
        print(report.render_text() if args.text else report.to_json())
        expected_opens = {
            f"{E_KEY}#{E_GENERATION}",
            f"{R_KEY}#{R_GENERATION}",
        }
        actual_opens = {
            f"{opened.name}#{opened.generation}" for opened in report.opened_objects
        }
        if report.status != STATUS_COMPLETE or actual_opens != expected_opens:
            print(
                f"demo self-check failed: status={report.status} opens={actual_opens}",
                file=sys.stderr,
            )
            return 1
        if any(opened.name == P_MARKER_KEY for opened in report.opened_objects):
            print(
                "demo self-check failed: directory marker was opened", file=sys.stderr
            )
            return 1
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
