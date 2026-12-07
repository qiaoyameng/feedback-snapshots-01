"""Incremental discovery and full-scan reconciliation with version-aware reads.

Directory caches can hand back stale listings, and a file's content can be
replaced in place while its path and length stay the same.  To keep those two
facts apart this module records:

* the *name* and its *advertised* version token, as last seen in a listing;
* the *actual* version token observed when content is read, kept in read
  records that are never overwritten by listing data.

Only a complete (full) listing is accepted as evidence that a name is absent.
A missing name in an incremental listing, or a failed read, is parked as
pending verification instead.  Reads that cannot prove they returned one single
version (the source changed underneath them) stay unconfirmed and do not
advance the ingestion checkpoint; versions confirmed earlier remain
queryable.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Self


class ConcurrentVersionError(RuntimeError):
    """Raised when a file changes version while it is open for reading."""

    def __init__(self, path: str, opened_version: str, closed_version: str):
        self.path = path
        self.opened_version = opened_version
        self.closed_version = closed_version
        super().__init__(
            f"{path} changed version mid-read: {opened_version!r} -> {closed_version!r}"
        )


@dataclass(frozen=True)
class ListingEntry:
    """One row of a directory listing: a name plus its advertised version."""

    path: str
    version: str
    size: int | None = None


@dataclass(frozen=True)
class ReadRecord:
    """The actual version touched by one read attempt."""

    path: str
    version: str
    scan: str
    confirmed: bool
    reason: str | None = None
    digest: str | None = None


@dataclass(frozen=True)
class AbsenceRecord:
    """A name confirmed absent, with the scan that supplies the evidence."""

    path: str
    scan: str
    evidence: str


@dataclass(frozen=True)
class ScanCoverage:
    """What a single listing did or did not cover."""

    scan: str
    complete: bool
    names: tuple[str, ...]


@dataclass
class _VersionedContent:
    version: str
    content: bytes


class VersionedFile:
    """Handle returned by :meth:`SourceDouble.open`.

    ``version`` is always read live from the source, so a swap performed while
    the handle is open is visible on close.
    """

    def __init__(self, source: SourceDouble, path: str):
        self._source = source
        self._path = path
        self._opened_version: str | None = None
        self._buffer = b""
        self._pos = 0
        self._pending_mutation: bytes | None = None

    def __enter__(self) -> Self:
        current = self._source._require(self._path)
        self._opened_version = current.version
        self._buffer = current.content
        self._pos = 0
        self._pending_mutation = self._source._pop_mutation_hook(self._path)
        self._source._log_open(self._path, current.version)
        return self

    @property
    def version(self) -> str:
        """Version the source currently holds for this path (live lookup)."""
        return self._source._require(self._path).version

    @property
    def opened_version(self) -> str:
        assert self._opened_version is not None
        return self._opened_version

    def read(self, size: int = -1) -> bytes:
        failure = self._source._pop_read_failure(self._path)
        if failure is not None:
            self._source._log_error(self._path, self.opened_version, failure)
            raise failure
        if size is None or size < 0:
            chunk = self._buffer[self._pos :]
        else:
            chunk = self._buffer[self._pos : self._pos + size]
        self._pos += len(chunk)
        if self._pending_mutation is not None:
            new_content = self._pending_mutation
            self._pending_mutation = None
            self._source.mutate(self._path, new_content)
        return chunk

    def __exit__(self, exc_type, exc, tb) -> bool:
        closed_version = self._source._current_version_or_none(self._path)
        self._source._log_close(
            self._path, self.opened_version, closed_version, exc_type
        )
        if exc_type is None and closed_version != self.opened_version:
            raise ConcurrentVersionError(
                self._path, self.opened_version, closed_version
            )
        return False


class SourceDouble:
    """In-memory source adapter with stable, observable version tokens.

    The adapter exposes a stable version token per listing entry and lets
    readers observe the *actual* version at open and close time.  Every read
    is appended to ``read_log`` so tests can verify which versions were really
    touched and whether each read was confirmed.
    """

    def __init__(self) -> None:
        self._history: dict[str, list[_VersionedContent]] = {}
        self._current: dict[str, str] = {}
        self._listing_cache: dict[str, list[ListingEntry]] = {}
        self._mutation_hooks: dict[str, bytes] = {}
        self._read_failures: dict[str, Exception] = {}
        self.read_log: list[dict] = []

    def put(self, path: str, content: bytes) -> str:
        version = f"v{len(self._history.setdefault(path, [])) + 1}"
        self._history[path].append(_VersionedContent(version, content))
        self._current[path] = version
        return version

    def mutate(self, path: str, content: bytes) -> str:
        """Replace content in place under a new version token."""
        if path not in self._history:
            raise FileNotFoundError(path)
        return self.put(path, content)

    def remove(self, path: str) -> None:
        self._require(path)
        self._current.pop(path)

    def exists(self, path: str) -> bool:
        return path in self._current

    def version_token(self, path: str) -> str:
        """Stable version token an adapter would attach to listing metadata."""
        return self._require(path).version

    def actual_version(self, path: str) -> str:
        """Version actually served if the path were opened right now."""
        return self._require(path).version

    def history(self, path: str) -> list[tuple[str, bytes]]:
        return [(item.version, item.content) for item in self._history[path]]

    def list_dir(
        self, *, complete: bool, use_cache: bool = False
    ) -> list[ListingEntry]:
        # One directory cache, mirroring fsspec's cached ``ls``: a later caller
        # asking for either kind of listing gets the same stale snapshot until
        # the cache is invalidated.
        if use_cache and self._listing_cache:
            return list(next(iter(self._listing_cache.values())))
        entries = [
            ListingEntry(path, current.version, len(current.content))
            for path, current in (
                (path, self._history[path][-1]) for path in sorted(self._current)
            )
        ]
        self._listing_cache["listing"] = list(entries)
        return list(entries)

    def invalidate_listing_cache(self) -> None:
        self._listing_cache.clear()

    def schedule_mutation_during_read(self, path: str, new_content: bytes) -> None:
        """Swap ``path`` to ``new_content`` on its next ``read()`` call."""
        self._require(path)
        self._mutation_hooks[path] = new_content

    def fail_next_read(self, path: str, error: Exception) -> None:
        self._require(path)
        self._read_failures[path] = error

    def open(self, path: str) -> VersionedFile:
        self._require(path)
        return VersionedFile(self, path)

    def _require(self, path: str) -> _VersionedContent:
        if path not in self._current:
            raise FileNotFoundError(path)
        return next(
            item
            for item in reversed(self._history[path])
            if item.version == self._current[path]
        )

    def _current_version_or_none(self, path: str) -> str | None:
        return self._current.get(path)

    def _pop_mutation_hook(self, path: str) -> bytes | None:
        return self._mutation_hooks.pop(path, None)

    def _pop_read_failure(self, path: str) -> Exception | None:
        return self._read_failures.pop(path, None)

    def _log_open(self, path: str, version: str) -> None:
        self.read_log.append(
            {
                "path": path,
                "opened_version": version,
                "closed_version": None,
                "confirmed": None,
                "error": None,
            }
        )

    def _log_close(
        self,
        path: str,
        opened_version: str,
        closed_version: str | None,
        exc_type: type | None,
    ) -> None:
        entry = self.read_log[-1]
        entry["closed_version"] = closed_version
        entry["confirmed"] = exc_type is None and closed_version == opened_version

    def _log_error(self, path: str, version: str, error: Exception) -> None:
        self.read_log[-1]["error"] = type(error).__name__
        self.read_log[-1]["confirmed"] = False


class ReconciliationLedger:
    """Keeps discovered names separate from the file versions actually read."""

    def __init__(self) -> None:
        self._scans: dict[str, ScanCoverage] = {}
        self._advertised: dict[str, str] = {}
        self._known_names: set[str] = set()
        self._reads: dict[str, list[ReadRecord]] = {}
        self._watermark: dict[str, tuple[str, str]] = {}
        self._absence: dict[str, AbsenceRecord] = {}
        self._pending: dict[str, set[str]] = {}

    def apply_listing(
        self,
        entries: list[ListingEntry],
        *,
        complete: bool,
        scan: str,
    ) -> ScanCoverage:
        """Book a listing.

        Replaying a scan id already seen is a no-op: an older list must never
        be re-booked.  An incremental listing neither confirms nor clears an
        absence; only a later complete listing can do either.
        """
        if scan in self._scans:
            return self._scans[scan]

        present = {entry.path for entry in entries}
        for entry in entries:
            self._known_names.add(entry.path)
            if entry.path in self._absence and not complete:
                # A stale or partial list cannot resurrect a name a full
                # scan has already confirmed absent.
                continue
            self._advertised[entry.path] = entry.version
            self._pending.setdefault(entry.path, set()).discard(
                "missing-from-incremental"
            )

        if complete:
            for path in present:
                self._absence.pop(path, None)
            for path in self._known_names - present:
                self._absence[path] = AbsenceRecord(
                    path=path, scan=scan, evidence="complete-listing"
                )
                self._pending.setdefault(path, set()).discard(
                    "missing-from-incremental"
                )
        else:
            for path in self._known_names - present:
                if path not in self._absence:
                    self._pending.setdefault(path, set()).add(
                        "missing-from-incremental"
                    )

        coverage = ScanCoverage(scan, complete, tuple(sorted(present)))
        self._scans[scan] = coverage
        return coverage

    def read_file(self, source: SourceDouble, path: str, *, scan: str) -> ReadRecord:
        """Read ``path`` and book the actual version, never the listed one."""
        try:
            with source.open(path) as handle:
                opened_version = handle.version
                data = handle.read()
        except ConcurrentVersionError as exc:
            record = ReadRecord(
                path=path,
                version=exc.opened_version,
                scan=scan,
                confirmed=False,
                reason="concurrent-version-change",
            )
            self._park(path, record, "concurrent-version-change")
            return record
        except Exception as exc:  # noqa: BLE001 - any read failure stays pending
            advertised = self._advertised.get(path)
            record = ReadRecord(
                path=path,
                version=advertised or "unknown",
                scan=scan,
                confirmed=False,
                reason=f"read-error:{type(exc).__name__}",
            )
            self._park(path, record, "read-error")
            return record

        record = ReadRecord(
            path=path,
            version=opened_version,
            scan=scan,
            confirmed=True,
            digest=hashlib.sha256(data).hexdigest(),
        )
        self._reads.setdefault(path, []).append(record)
        self._watermark[path] = (opened_version, scan)
        for reason in ("concurrent-version-change", "read-error"):
            self._pending.setdefault(path, set()).discard(reason)
        return record

    def _park(self, path: str, record: ReadRecord, reason: str) -> None:
        self._reads.setdefault(path, []).append(record)
        self._pending.setdefault(path, set()).add(reason)

    def advertised_version(self, path: str) -> str | None:
        return self._advertised.get(path)

    def read_records(self, path: str) -> list[ReadRecord]:
        return list(self._reads.get(path, ()))

    def confirmed_versions(self, path: str) -> list[str]:
        return [
            record.version for record in self._reads.get(path, ()) if record.confirmed
        ]

    def is_confirmed(self, path: str, version: str) -> bool:
        return any(
            record.confirmed and record.version == version
            for record in self._reads.get(path, ())
        )

    def watermark(self, path: str) -> tuple[str, str] | None:
        """Last ``(version, scan)`` confirmed; untouched by failed reads."""
        return self._watermark.get(path)

    def absence(self, path: str) -> AbsenceRecord | None:
        return self._absence.get(path)

    def pending_reasons(self, path: str) -> set[str]:
        return set(self._pending.get(path, ()))

    def coverage(self, scan: str) -> ScanCoverage | None:
        return self._scans.get(scan)

    @property
    def known_names(self) -> set[str]:
        return set(self._known_names)


__all__ = [
    "AbsenceRecord",
    "ConcurrentVersionError",
    "ListingEntry",
    "ReadRecord",
    "ReconciliationLedger",
    "ScanCoverage",
    "SourceDouble",
    "VersionedFile",
]
