"""GCS daily business-time registration and reconciliation.

A daily GCS report must keep two independent clocks for every object version:

* the real storage modification time (the GCS ``updated`` field / ``mtime``),
  which is read from object metadata and never requires reading the object
  body;
* the supplier-declared business time (the ``business_time`` entry in the
  object's user metadata), which may be corrected by a later metadata
  metageneration and is bucketed by the calendar date written in its own UTC
  offset.

Reconciliation notifications carry the exact ``(name, generation,
metageneration)`` that has to be checked.  Directory listings (and the
``dircache``) are fine for discovery, but a confirmation proof has to read the
object metadata fresh and match the notification item by item; when the live
read only exposes a newer metageneration, a previously stored handover receipt
for the targeted version is used as the proof.  Without either a matching live
version or a stored receipt the object is reported as pending verification.

Every incoming metadata delivery is recorded once in a handover window under
a unique, non-repeating receipt number.  Receipts are the only evidence used by
history, updates, withdrawals and reopening of published daily accounts.
Revocation references a single receipt number and never silently promotes an
older receipt back to the latest business time.
"""

from __future__ import annotations

import inspect
import re
import threading
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Callable, Iterable

__all__ = [
    "CONFIRMED",
    "PENDING",
    "REVOKED",
    "PROVENANCE_LIVE",
    "PROVENANCE_RECEIPT",
    "PROVENANCE_NONE",
    "DailyReportError",
    "DuplicateReceiptError",
    "ReceiptNotFoundError",
    "AccountNotFoundError",
    "ReconciliationNotice",
    "Receipt",
    "Revocation",
    "ConfirmationResult",
    "LedgerEntry",
    "DailyAccount",
    "RefreshResult",
    "HandoverWindow",
    "DailyReport",
    "DailyReportRegistry",
    "ObjectInfoReader",
    "InMemoryObjectReader",
    "GCSFSInfoReader",
    "parse_timestamp",
    "business_date_of",
    "versions_equal",
    "version_sort_key",
]

CONFIRMED = "confirmed"
PENDING = "pending"
REVOKED = "revoked"

PROVENANCE_LIVE = "live"
PROVENANCE_RECEIPT = "receipt"
PROVENANCE_NONE = "none"

_RECEIPT_ID_PREFIX = "RCV"


class DailyReportError(Exception):
    """Base class for daily-report workflow errors."""


class DuplicateReceiptError(DailyReportError):
    """A receipt number is already used by another handover record."""


class ReceiptNotFoundError(DailyReportError):
    """No stored receipt carries the requested receipt number."""


class AccountNotFoundError(DailyReportError):
    """No published daily account exists for the requested date/revision."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def parse_timestamp(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp (including a trailing ``Z``) to aware UTC."""
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        if not text:
            return None
        if text.endswith("Z") or text.endswith("z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def business_date_of(business_time: Any) -> str | None:
    """Return the business day under the offset declared in ``business_time``.

    The date is the wall-calendar date of the timestamp as supplied (for
    example ``2026-01-31T23:50:00+08:00`` -> ``2026-01-31``), never the UTC
    date and never a date after converting to another timezone.
    """
    if business_time is None:
        return None
    if isinstance(business_time, datetime):
        wall = business_time
    else:
        text = str(business_time).strip()
        if not text:
            return None
        if text.endswith("Z") or text.endswith("z"):
            text = text[:-1] + "+00:00"
        try:
            wall = datetime.fromisoformat(text)
        except ValueError:
            return None
    return wall.date().isoformat()


def _numeric_version(value: Any) -> int | None:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if value is None:
        return None
    text = str(value).strip()
    if text.isdigit():
        return int(text)
    match = re.search(r"(\d+)\s*$", text)
    if match:
        return int(match.group(1))
    match = re.search(r"(\d+)", text)
    return int(match.group(1)) if match else None


def versions_equal(left: Any, right: Any) -> bool:
    """Compare generation/metageneration labels, tolerating ``g1`` vs ``1``."""
    if left is None or right is None:
        return left is right
    if left == right:
        return True
    left_number = _numeric_version(left)
    right_number = _numeric_version(right)
    return (
        left_number is not None
        and right_number is not None
        and left_number == right_number
    )


def version_sort_key(value: Any) -> tuple:
    """Order version labels so ``m1 < m2 < m3`` and real numeric generations order."""
    if value is None:
        return (0, 0, "")
    if isinstance(value, bool):
        return (2, int(value), "")
    if isinstance(value, (int, float)):
        return (2, int(value), "")
    text = str(value)
    number = _numeric_version(text)
    if text.strip().isdigit():
        return (2, number or 0, text)
    return (1, number or 0, text)


def _names_match(actual: Any, expected: Any) -> bool:
    if actual is None or expected is None:
        return False
    actual_text = str(actual).strip().strip("/")
    expected_text = str(expected).strip().strip("/")
    if actual_text == expected_text:
        return True
    if actual_text.replace("gs://", "") == expected_text.replace("gs://", ""):
        return True
    if actual_text.endswith("/" + expected_text) or expected_text.endswith(
        "/" + actual_text
    ):
        return True
    actual_tail = actual_text.rsplit("/", 1)[-1]
    expected_tail = expected_text.rsplit("/", 1)[-1]
    return bool(actual_tail) and actual_tail == expected_tail


def _business_times_match(expected: Any, actual: Any) -> bool:
    if expected is None:
        return True
    if actual is None:
        return False
    if str(expected) == str(actual):
        return True
    expected_dt = parse_timestamp(expected)
    actual_dt = parse_timestamp(actual)
    return (
        expected_dt is not None and actual_dt is not None and expected_dt == actual_dt
    )


def _coerce_date(value: Any) -> str:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, datetime):
        return value.date().isoformat()
    text = str(value).strip()
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError as exc:
        raise DailyReportError(f"Unrecognized business date: {value!r}") from exc


@dataclass
class ReconciliationNotice:
    """A reconciliation notification for one object metadata version."""

    name: str
    generation: Any
    metageneration: Any = None
    business_time: str | None = None
    metadata: dict[str, Any] | None = None
    updated: str | None = None
    source: str | None = None
    notice_id: str | None = None
    received_at: datetime | None = None

    def metadata_payload(self) -> dict[str, Any]:
        payload = dict(self.metadata or {})
        if self.business_time is not None:
            payload["business_time"] = self.business_time
        return payload

    @classmethod
    def from_object_info(
        cls,
        info: dict[str, Any],
        *,
        source: str | None = None,
        notice_id: str | None = None,
        received_at: datetime | None = None,
    ) -> "ReconciliationNotice":
        metadata = dict(info.get("metadata") or {})
        business_time = metadata.get("business_time")
        return cls(
            name=info.get("name"),
            generation=info.get("generation"),
            metageneration=info.get("metageneration"),
            business_time=business_time,
            metadata=metadata,
            updated=info.get("updated"),
            source=source,
            notice_id=notice_id,
            received_at=received_at,
        )


@dataclass
class Revocation:
    """An approved withdrawal of one specific receipt."""

    receipt_id: str
    revoked_at: datetime
    actor: str | None = None
    reason: str | None = None


@dataclass
class Receipt:
    """An immutable handover record of one received metadata delivery."""

    receipt_id: str
    name: str
    generation: Any
    metageneration: Any
    received_at: datetime
    raw_metadata: dict[str, Any]
    source: str | None = None
    notice_id: str | None = None
    updated: str | None = None
    sequence: int = 0
    confirmed: bool = False
    confirmed_at: datetime | None = None
    proof: str | None = None
    revocation: Revocation | None = None

    @property
    def revoked(self) -> bool:
        return self.revocation is not None

    @property
    def receipt_number(self) -> str:
        return self.receipt_id

    @property
    def object_name(self) -> str:
        return self.name

    @property
    def metadata(self) -> dict[str, Any]:
        return self.raw_metadata

    @property
    def business_time(self) -> str | None:
        value = self.raw_metadata.get("business_time")
        return str(value) if value is not None else None

    def version_tuple(self) -> tuple:
        return (
            version_sort_key(self.generation),
            version_sort_key(self.metageneration),
            self.sequence,
        )

    def object_info(self) -> dict[str, Any]:
        """Rebuild the gcsfs-style object info evidenced by this receipt."""
        info: dict[str, Any] = {
            "name": self.name,
            "generation": self.generation,
            "metageneration": self.metageneration,
            "type": "file",
            "metadata": dict(self.raw_metadata),
        }
        updated = self.updated or self.raw_metadata.get("updated")
        if updated is not None:
            info["updated"] = updated
            parsed = parse_timestamp(updated)
            if parsed is not None:
                info["mtime"] = parsed
        return info

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "name": self.name,
            "generation": self.generation,
            "metageneration": self.metageneration,
            "received_at": self.received_at.isoformat(),
            "confirmed": self.confirmed,
            "confirmed_at": (
                self.confirmed_at.isoformat() if self.confirmed_at else None
            ),
            "proof": self.proof,
            "raw_metadata": dict(self.raw_metadata),
            "source": self.source,
            "notice_id": self.notice_id,
            "updated": self.updated,
            "sequence": self.sequence,
            "revoked": self.revoked,
            "revocation": (
                {
                    "receipt_id": self.revocation.receipt_id,
                    "revoked_at": self.revocation.revoked_at.isoformat(),
                    "actor": self.revocation.actor,
                    "reason": self.revocation.reason,
                }
                if self.revocation
                else None
            ),
        }


class ConfirmationResult(dict):
    """Object-info-shaped confirmation proof.

    The mapping itself is the matched object information (so
    ``result["name"]`` / ``result["generation"]`` /
    ``result["metageneration"]`` / ``result["metadata"]["business_time"]``
    line up with the notification), augmented with ``status``,
    ``provenance`` and receipt evidence.  Attribute access is supported as
    well (``result.status``).
    """

    def __getattr__(self, item: str) -> Any:
        try:
            return self[item]
        except KeyError as exc:
            raise AttributeError(item) from exc

    @property
    def ok(self) -> bool:
        return self.get("status") == CONFIRMED

    @property
    def verified(self) -> bool:
        return self.get("status") == CONFIRMED

    @property
    def pending(self) -> bool:
        return self.get("status") == PENDING

    @property
    def needs_verification(self) -> bool:
        return self.get("status") != CONFIRMED

    @property
    def revoked(self) -> bool:
        return self.get("status") == REVOKED


@dataclass(frozen=True)
class LedgerEntry:
    """One row of a daily report: both clocks and the verification state."""

    name: str
    generation: Any
    metageneration: Any
    status: str
    business_time: str | None = None
    business_date: str | None = None
    actual_modified_at: str | None = None
    receipt_id: str | None = None
    source: str | None = None
    provenance: str | None = None
    reason: str | None = None

    @property
    def actual_modified(self) -> str | None:
        return self.actual_modified_at

    @property
    def object_name(self) -> str:
        return self.name

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "object_name": self.name,
            "generation": self.generation,
            "metageneration": self.metageneration,
            "status": self.status,
            "state": self.status,
            "business_time": self.business_time,
            "business_date": self.business_date,
            "actual_modified_at": self.actual_modified_at,
            "actual_modified": self.actual_modified_at,
            "modified_at": self.actual_modified_at,
            "receipt_id": self.receipt_id,
            "receipt_number": self.receipt_id,
            "source": self.source,
            "provenance": self.provenance,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class DailyAccount:
    """An immutable published daily account snapshot."""

    date: str
    account_id: str
    revision: int
    published_at: datetime
    entries: tuple[LedgerEntry, ...] = field(default_factory=tuple)
    actor: str | None = None
    note: str | None = None

    def entry_for(self, name: str) -> LedgerEntry | None:
        return next((entry for entry in self.entries if entry.name == name), None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "date": self.date,
            "account_id": self.account_id,
            "revision": self.revision,
            "published_at": self.published_at.isoformat(),
            "actor": self.actor,
            "note": self.note,
            "entries": [entry.to_dict() for entry in self.entries],
        }


@dataclass(frozen=True)
class RefreshResult:
    """Outcome of a targeted re-check; only affected objects/dates are touched."""

    names: tuple[str, ...]
    affected_dates: dict[str, tuple[str, ...]]
    republished: tuple[str, ...]
    metadata_reads: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "names": list(self.names),
            "affected_dates": {
                name: list(dates) for name, dates in self.affected_dates.items()
            },
            "republished": list(self.republished),
            "metadata_reads": self.metadata_reads,
        }


class ObjectInfoReader:
    """Duck-typed reader returning fresh object metadata for a path.

    Implementations expose ``info(path, *, generation=None,
    metageneration=None)`` and must perform a metadata-only read (no object
    body).  :class:`InMemoryObjectReader` and :class:`GCSFSInfoReader` are
    the bundled implementations.
    """

    def info(
        self,
        path: str,
        *,
        generation: Any = None,
        metageneration: Any = None,
    ) -> dict[str, Any]:
        raise NotImplementedError


class InMemoryObjectReader:
    """Scriptable metadata reader used by tests and offline workflows.

    ``current`` maps the real object name to the metadata resource the
    "storage side" currently returns for that name's generation.  Each call
    is recorded in ``calls`` so tests can assert that a confirmation performs
    exactly one targeted metadata read.
    """

    def __init__(self, objects: dict[str, dict[str, Any]] | None = None) -> None:
        self.current: dict[str, dict[str, Any]] = dict(objects or {})
        self.generation_views: dict[tuple[str, Any], dict[str, Any]] = {}
        self.calls: list[tuple[str, Any, Any]] = []
        self.read_count = 0

    def set_object(self, name: str, info: dict[str, Any]) -> None:
        self.current[name] = dict(info)

    def set_generation(self, name: str, generation: Any, info: dict[str, Any]) -> None:
        self.generation_views[(name, generation)] = dict(info)

    def info(
        self,
        path: str,
        *,
        generation: Any = None,
        metageneration: Any = None,
    ) -> dict[str, Any]:
        self.calls.append((path, generation, metageneration))
        self.read_count += 1
        tail = str(path).rstrip("/").rsplit("/", 1)[-1]
        info = None
        if generation is not None:
            info = self.generation_views.get((path, generation))
            if info is None:
                info = self.generation_views.get((tail, generation))
        if info is None:
            info = self.current.get(path)
            if info is None:
                info = self.current.get(tail)
        if info is None:
            raise FileNotFoundError(path)
        return dict(info)


class GCSFSInfoReader:
    """Adapter that reads object metadata through a :class:`gcsfs.GCSFileSystem`.

    The read uses the cache-bypassing ``read_object_metadata`` path (a single
    ``storage.objects.get``), so a stale directory listing can never mask the
    metadata version that the reconciliation notification targets.
    """

    def __init__(self, fs: Any) -> None:
        self.fs = fs
        self.calls: list[tuple[str, Any, Any]] = []
        self.read_count = 0

    def info(
        self,
        path: str,
        *,
        generation: Any = None,
        metageneration: Any = None,
    ) -> dict[str, Any]:
        self.calls.append((path, generation, metageneration))
        self.read_count += 1
        return self.fs.read_object_metadata(path, generation=generation)


class HandoverWindow:
    """A shift handover window issuing unique, non-repeating receipt numbers."""

    def __init__(
        self,
        window_id: str | None = None,
        *,
        id_prefix: str = _RECEIPT_ID_PREFIX,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.window_id = window_id or f"HANDOVER-{uuid.uuid4().hex[:8]}"
        self.id_prefix = id_prefix
        self._clock = clock or _now
        self._sequence = 0
        self._receipts: dict[str, Receipt] = {}
        self._by_version: dict[tuple[str, Any, Any], list[str]] = {}
        self._lock = threading.RLock()

    def issue_receipt_id(self) -> str:
        with self._lock:
            self._sequence += 1
            return f"{self.id_prefix}-{self._sequence:06d}"

    def receive(
        self,
        notice: ReconciliationNotice | dict[str, Any] | None = None,
        *,
        receipt_id: str | None = None,
        name: str | None = None,
        generation: Any = None,
        metageneration: Any = None,
        business_time: str | None = None,
        metadata: dict[str, Any] | None = None,
        updated: str | None = None,
        source: str | None = None,
        notice_id: str | None = None,
        received_at: datetime | None = None,
    ) -> Receipt:
        if notice is not None:
            if isinstance(notice, ReconciliationNotice):
                data = notice
            elif isinstance(notice, dict):
                data = ReconciliationNotice(
                    name=notice.get("name") or notice.get("object_name"),
                    generation=notice.get("generation"),
                    metageneration=notice.get("metageneration"),
                    business_time=notice.get("business_time"),
                    metadata=notice.get("metadata"),
                    updated=notice.get("updated"),
                    source=notice.get("source"),
                    notice_id=notice.get("notice_id"),
                    received_at=notice.get("received_at"),
                )
            else:
                data = ReconciliationNotice(
                    name=getattr(notice, "name", None)
                    or getattr(notice, "object_name", None),
                    generation=getattr(notice, "generation", None),
                    metageneration=getattr(notice, "metageneration", None),
                    business_time=getattr(notice, "business_time", None),
                    metadata=getattr(notice, "metadata", None),
                    updated=getattr(notice, "updated", None),
                    source=getattr(notice, "source", None),
                    notice_id=getattr(notice, "notice_id", None),
                    received_at=getattr(notice, "received_at", None),
                )
            name = data.name if name is None else name
            generation = data.generation if generation is None else generation
            metageneration = (
                data.metageneration if metageneration is None else metageneration
            )
            business_time = (
                data.business_time if business_time is None else business_time
            )
            metadata = data.metadata if metadata is None else metadata
            updated = data.updated if updated is None else updated
            source = data.source if source is None else source
            notice_id = data.notice_id if notice_id is None else notice_id
            received_at = data.received_at if received_at is None else received_at

        if not name or generation is None:
            raise DailyReportError(
                "A handover receipt requires a real object name and generation"
            )

        with self._lock:
            if receipt_id is None:
                receipt_id = self.issue_receipt_id()
                sequence = self._sequence
            else:
                if receipt_id in self._receipts:
                    raise DuplicateReceiptError(
                        f"Receipt number already used in window {self.window_id}: "
                        f"{receipt_id}"
                    )
                self._sequence += 1
                sequence = self._sequence
            payload = dict(metadata or {})
            if business_time is not None:
                payload["business_time"] = business_time
            timestamp = received_at or self._clock()
            if isinstance(timestamp, str):
                timestamp = parse_timestamp(timestamp) or self._clock()
            receipt = Receipt(
                receipt_id=receipt_id,
                name=str(name),
                generation=generation,
                metageneration=metageneration,
                received_at=timestamp,
                raw_metadata=payload,
                source=source,
                notice_id=notice_id,
                updated=updated,
                sequence=sequence,
            )
            self._receipts[receipt_id] = receipt
            key = (receipt.name, receipt.generation, receipt.metageneration)
            self._by_version.setdefault(key, []).append(receipt_id)
            return receipt

    def get(self, receipt_id: str) -> Receipt:
        try:
            return self._receipts[receipt_id]
        except KeyError as exc:
            raise ReceiptNotFoundError(f"Unknown receipt number: {receipt_id}") from exc

    def all(self) -> list[Receipt]:
        with self._lock:
            return [self._receipts[rid] for rid in sorted(self._receipts)]

    def names(self) -> list[str]:
        with self._lock:
            return sorted({receipt.name for receipt in self._receipts.values()})

    def for_version(
        self, name: str, generation: Any, metageneration: Any = None
    ) -> list[Receipt]:
        with self._lock:
            matches = [
                receipt
                for receipt in self._receipts.values()
                if _names_match(receipt.name, name)
                and versions_equal(receipt.generation, generation)
                and (
                    metageneration is None
                    or receipt.metageneration is None
                    or versions_equal(receipt.metageneration, metageneration)
                )
            ]
        return sorted(matches, key=lambda receipt: receipt.version_tuple())

    def history(self, name: str) -> list[Receipt]:
        with self._lock:
            matches = [
                receipt
                for receipt in self._receipts.values()
                if _names_match(receipt.name, name)
            ]
        return sorted(matches, key=lambda receipt: receipt.version_tuple())

    def latest_for_name(self, name: str) -> Receipt | None:
        history = self.history(name)
        return history[-1] if history else None

    def query(
        self,
        *,
        name: str | None = None,
        source: str | None = None,
        generation: Any = None,
        metageneration: Any = None,
        revoked: bool | None = None,
    ) -> list[Receipt]:
        with self._lock:
            receipts = list(self._receipts.values())
        result = []
        for receipt in receipts:
            if name is not None and not _names_match(receipt.name, name):
                continue
            if source is not None and receipt.source != source:
                continue
            if generation is not None and not versions_equal(
                receipt.generation, generation
            ):
                continue
            if metageneration is not None and not versions_equal(
                receipt.metageneration, metageneration
            ):
                continue
            if revoked is True and not receipt.revoked:
                continue
            if revoked is False and receipt.revoked:
                continue
            result.append(receipt)
        return sorted(
            result, key=lambda receipt: (receipt.sequence, receipt.receipt_id)
        )

    def revoke(
        self,
        receipt_id: str,
        *,
        actor: str | None = None,
        reason: str | None = None,
        revoked_at: datetime | None = None,
    ) -> Revocation:
        with self._lock:
            receipt = self.get(receipt_id)
            if receipt.revocation is None:
                revocation = Revocation(
                    receipt_id=receipt_id,
                    revoked_at=revoked_at or self._clock(),
                    actor=actor,
                    reason=reason,
                )
                receipt.revocation = revocation
            return receipt.revocation


class DailyReport:
    """Register business times, prove notifications with ``info``, publish daily accounts."""

    def __init__(
        self,
        reader: ObjectInfoReader | Callable[..., dict] | Any | None = None,
        window: HandoverWindow | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
        fs: Any = None,
        filesystem: Any = None,
    ) -> None:
        self.clock = clock or _now
        self.window = window or HandoverWindow(clock=self.clock)
        self.reader = self._coerce_reader(reader, fs or filesystem)
        self._lock = threading.RLock()
        self._pointers: dict[str, str | None] = {}
        self._discovered: dict[str, dict[str, Any]] = {}
        self._accounts: dict[str, list[DailyAccount]] = {}
        self._account_sequence = 0
        self.read_calls: list[tuple[str, Any, Any]] = []
        self.read_count = 0
        self.confirmations: list[ConfirmationResult] = []

    @staticmethod
    def _coerce_reader(reader: Any, fs: Any) -> Any:
        candidate = reader if reader is not None else fs
        if candidate is None:
            return None
        if isinstance(candidate, GCSFSInfoReader) or isinstance(
            candidate, InMemoryObjectReader
        ):
            return candidate
        if hasattr(candidate, "read_object_metadata"):
            return GCSFSInfoReader(candidate)
        return candidate

    # ------------------------------------------------------------------ intake

    def receive(
        self,
        notice: ReconciliationNotice | dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> Receipt:
        """Record an incoming metadata delivery and return its unique receipt."""
        return self.window.receive(notice, **kwargs)

    register_notification = receive
    register = receive
    record_receipt = receive
    add_notification = receive

    def discover(
        self, listings: Iterable[dict[str, Any]], *, source: str | None = None
    ) -> int:
        """Index directory-listing entries used only for discovery.

        Cached directory results stay usable for every other object; this never
        creates receipts and never issues metadata reads.
        """
        count = 0
        for entry in listings:
            name = entry.get("name")
            if not name:
                continue
            stored = dict(entry)
            if source is not None and not stored.get("source"):
                stored["source"] = source
            self._discovered[str(name)] = stored
            count += 1
        return count

    observe_listing = discover

    # ------------------------------------------------------------- info proof

    def info(
        self,
        target: Receipt | ReconciliationNotice | dict[str, Any] | str | None = None,
        *,
        receipt_id: str | None = None,
        name: str | None = None,
        generation: Any = None,
        metageneration: Any = None,
        business_time: str | None = None,
        metadata: dict[str, Any] | None = None,
        source: str | None = None,
        use_reader: bool = True,
    ) -> ConfirmationResult:
        """Return object info matching the notification, or an explicit pending result.

        This is the designated confirmation ``info`` query.  It performs at most
        one fresh metadata read for the targeted object; directory caches are
        bypassed by the reader adapter.  A live version that matches the
        notification item by item yields ``status="confirmed"`` with
        ``provenance="live"``.  If the live side only exposes a newer
        metageneration but the exact old receipt is stored, the receipt evidence
        is returned (``provenance="receipt"``).  Otherwise the result is
        ``status="pending"`` with the concrete reasons.

        A :class:`Receipt` or ``receipt_id`` targets a recorded handover item.
        A bare notice / ``name`` + ``generation`` query is a verification
        request only; the stored receipt store is consulted for the
        old-version fallback.
        """
        receipt, notice = self._resolve_target(
            target,
            receipt_id=receipt_id,
            name=name,
            generation=generation,
            metageneration=metageneration,
            business_time=business_time,
            metadata=metadata,
            source=source,
        )
        target_ref: Receipt | ReconciliationNotice = receipt or notice

        expected_business_time = (
            receipt.business_time if receipt is not None else notice.business_time
        )

        live_info: dict[str, Any] | None = None
        read_error: str | None = None
        if use_reader and self.reader is not None:
            live_info, read_error = self._read_live(
                target_ref.name,
                target_ref.generation,
                target_ref.metageneration,
            )

        if live_info is not None:
            mismatches = self._compare(live_info, target_ref, expected_business_time)
            if not mismatches:
                evidence_receipt = receipt
                if evidence_receipt is None:
                    candidates = self.window.for_version(
                        target_ref.name,
                        target_ref.generation,
                        target_ref.metageneration,
                    )
                    evidence_receipt = candidates[-1] if candidates else None
                if evidence_receipt is not None and evidence_receipt.revoked:
                    return self._revoked_result(evidence_receipt, live_info)
                result = self._confirmed_result(
                    live_info,
                    evidence_receipt,
                    provenance=PROVENANCE_LIVE,
                )
                if evidence_receipt is not None:
                    self._record_confirmation(evidence_receipt, result)
                else:
                    self.confirmations.append(result)
                return result
            read_error = "mismatch:" + ";".join(mismatches)

        fallback_receipt = receipt
        if fallback_receipt is None:
            candidates = self.window.for_version(
                target_ref.name,
                target_ref.generation,
                target_ref.metageneration,
            )
            if expected_business_time is not None:
                time_matches = [
                    candidate
                    for candidate in candidates
                    if _business_times_match(
                        expected_business_time, candidate.business_time
                    )
                ]
                if time_matches:
                    candidates = time_matches
            fallback_receipt = candidates[-1] if candidates else None

        if fallback_receipt is not None:
            if fallback_receipt.revoked:
                return self._revoked_result(
                    fallback_receipt, fallback_receipt.object_info()
                )
            result = self._confirmed_result(
                fallback_receipt.object_info(),
                fallback_receipt,
                provenance=PROVENANCE_RECEIPT,
                detail=read_error,
            )
            self._record_confirmation(fallback_receipt, result)
            return result

        return self._pending_result(
            name=target_ref.name,
            generation=target_ref.generation,
            metageneration=target_ref.metageneration,
            reasons=[read_error]
            if read_error
            else ["no_matching_receipt_or_live_version"],
        )

    confirm = info
    confirm_info = info
    verify = info
    check_info = info

    def _resolve_target(
        self,
        target: Any,
        *,
        receipt_id: str | None,
        name: str | None,
        generation: Any,
        metageneration: Any,
        business_time: str | None,
        metadata: dict[str, Any] | None,
        source: str | None,
    ) -> tuple[Receipt | None, ReconciliationNotice | None]:
        if receipt_id is not None:
            return self.window.get(receipt_id), None

        if isinstance(target, Receipt):
            return target, None

        if isinstance(target, str):
            return self.window.get(target), None

        if isinstance(target, ReconciliationNotice):
            return None, target

        if target is not None:
            notice = self._notice_from_duck(target)
            if notice is None and isinstance(target, dict):
                notice = ReconciliationNotice(
                    name=target.get("name") or target.get("object_name"),
                    generation=target.get("generation"),
                    metageneration=target.get("metageneration"),
                    business_time=target.get("business_time"),
                    metadata=target.get("metadata"),
                    updated=target.get("updated"),
                    source=target.get("source"),
                    notice_id=target.get("notice_id"),
                )
            if notice is not None:
                return None, notice

        if name is not None and generation is not None:
            notice = ReconciliationNotice(
                name=name,
                generation=generation,
                metageneration=metageneration,
                business_time=business_time,
                metadata=metadata,
                source=source,
            )
            return None, notice

        raise DailyReportError(
            "info() requires a receipt, a reconciliation notice, or name + generation"
        )

    @staticmethod
    def _notice_from_duck(target: Any) -> ReconciliationNotice | None:
        if not (hasattr(target, "name") and hasattr(target, "generation")):
            return None
        return ReconciliationNotice(
            name=getattr(target, "name"),
            generation=getattr(target, "generation"),
            metageneration=getattr(target, "metageneration", None),
            business_time=getattr(target, "business_time", None),
            metadata=getattr(target, "metadata", None),
            updated=getattr(target, "updated", None),
            source=getattr(target, "source", None),
            notice_id=getattr(target, "notice_id", None),
        )

    def _read_live(
        self, name: str, generation: Any, metageneration: Any
    ) -> tuple[dict[str, Any] | None, str | None]:
        reader = self.reader
        if reader is None:
            return None, "no_reader"
        self.read_count += 1
        self.read_calls.append((name, generation, metageneration))
        try:
            read_method = getattr(reader, "info", None)
            if read_method is None and callable(reader):
                read_method = reader
            if read_method is None:
                return None, "reader_has_no_info"
            if self._reader_accepts_versions(read_method):
                info = read_method(
                    name,
                    generation=generation,
                    metageneration=metageneration,
                )
            else:
                try:
                    info = read_method(name, generation=generation)
                except TypeError:
                    info = read_method(name)
            if not isinstance(info, dict):
                return None, "reader_returned_non_mapping"
            return dict(info), None
        except FileNotFoundError:
            return None, "live_object_not_found"
        except Exception as exc:  # noqa: BLE001 - any reader failure is a pending signal
            return None, f"reader_error:{type(exc).__name__}:{exc}"

    @staticmethod
    def _reader_accepts_versions(method: Callable[..., Any]) -> bool:
        try:
            signature = inspect.signature(method)
        except (TypeError, ValueError):
            return True
        parameters = signature.parameters
        if any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        ):
            return True
        return "generation" in parameters and "metageneration" in parameters

    @staticmethod
    def _compare(
        info: dict[str, Any],
        target: Receipt | ReconciliationNotice,
        expected_business_time: str | None,
    ) -> list[str]:
        mismatches: list[str] = []
        expected_name = target.name
        expected_generation = target.generation
        expected_metageneration = target.metageneration

        if not _names_match(info.get("name"), expected_name):
            mismatches.append(f"name:{info.get('name')!r}!={expected_name!r}")
        if not versions_equal(info.get("generation"), expected_generation):
            mismatches.append(
                f"generation:{info.get('generation')!r}!={expected_generation!r}"
            )
        if expected_metageneration is not None and not versions_equal(
            info.get("metageneration"), expected_metageneration
        ):
            mismatches.append(
                f"metageneration:{info.get('metageneration')!r}"
                f"!={expected_metageneration!r}"
            )

        if expected_business_time is not None:
            metadata = info.get("metadata") or {}
            actual_business_time = metadata.get("business_time")
            if not _business_times_match(expected_business_time, actual_business_time):
                mismatches.append(
                    f"business_time:{actual_business_time!r}"
                    f"!={expected_business_time!r}"
                )
        return mismatches

    def _confirmed_result(
        self,
        object_info: dict[str, Any],
        receipt: Receipt | None,
        *,
        provenance: str,
        detail: str | None = None,
    ) -> ConfirmationResult:
        metadata = object_info.get("metadata") or {}
        business_time = metadata.get("business_time")
        result = ConfirmationResult(object_info)
        result.update(
            {
                "status": CONFIRMED,
                "state": CONFIRMED,
                "confirmed": True,
                "verified": True,
                "matched": True,
                "pending": False,
                "needs_verification": False,
                "provenance": provenance,
                "receipt_id": receipt.receipt_id if receipt else None,
                "receipt_number": receipt.receipt_id if receipt else None,
                "notice_id": receipt.notice_id if receipt else None,
                "source": receipt.source if receipt else object_info.get("source"),
                "business_time": business_time,
                "business_date": business_date_of(business_time),
                "actual_modified_at": object_info.get("updated"),
                "actual_modified": object_info.get("updated"),
                "target_generation": (
                    receipt.generation if receipt else object_info.get("generation")
                ),
                "target_metageneration": (
                    receipt.metageneration
                    if receipt
                    else object_info.get("metageneration")
                ),
                "live_metageneration": object_info.get("metageneration"),
                "info": dict(object_info),
                "reason": detail,
                "reasons": [],
            }
        )
        return result

    def _pending_result(
        self,
        *,
        name: Any,
        generation: Any,
        metageneration: Any,
        reasons: list[str],
    ) -> ConfirmationResult:
        return ConfirmationResult(
            {
                "name": name,
                "object_name": name,
                "generation": generation,
                "metageneration": metageneration,
                "status": PENDING,
                "state": PENDING,
                "confirmed": False,
                "verified": False,
                "matched": False,
                "pending": True,
                "needs_verification": True,
                "provenance": PROVENANCE_NONE,
                "receipt_id": None,
                "receipt_number": None,
                "info": None,
                "business_time": None,
                "business_date": None,
                "actual_modified_at": None,
                "actual_modified": None,
                "reason": ";".join(reasons) if reasons else None,
                "reasons": reasons,
            }
        )

    def _revoked_result(
        self, receipt: Receipt, object_info: dict[str, Any]
    ) -> ConfirmationResult:
        result = ConfirmationResult(object_info)
        result.update(
            {
                "status": REVOKED,
                "state": REVOKED,
                "confirmed": False,
                "verified": False,
                "matched": False,
                "pending": True,
                "needs_verification": True,
                "provenance": PROVENANCE_RECEIPT,
                "receipt_id": receipt.receipt_id,
                "receipt_number": receipt.receipt_id,
                "object_name": receipt.name,
                "source": receipt.source,
                "business_time": receipt.business_time,
                "business_date": business_date_of(receipt.business_time),
                "actual_modified_at": object_info.get("updated"),
                "actual_modified": object_info.get("updated"),
                "info": dict(object_info),
                "reason": "receipt_revoked",
                "reasons": ["receipt_revoked"],
            }
        )
        return result

    def _record_confirmation(
        self, receipt: Receipt, result: ConfirmationResult
    ) -> None:
        with self._lock:
            receipt.confirmed = True
            receipt.confirmed_at = self.clock()
            receipt.proof = result.get("provenance")
            self.confirmations.append(result)
            if result.get("status") == CONFIRMED and not receipt.revoked:
                current_id = self._pointers.get(receipt.name)
                if current_id is None:
                    self._pointers[receipt.name] = receipt.receipt_id
                else:
                    current = self.window.get(current_id)
                    if receipt.version_tuple() >= current.version_tuple():
                        self._pointers[receipt.name] = receipt.receipt_id

    # ------------------------------------------------------------- revocation

    def revoke(
        self,
        receipt_id: str,
        *,
        actor: str | None = None,
        reason: str | None = None,
        revoked_at: datetime | None = None,
    ) -> Revocation:
        """Approve withdrawal of one specific confirmed metadata receipt."""
        with self._lock:
            revocation = self.window.revoke(
                receipt_id, actor=actor, reason=reason, revoked_at=revoked_at
            )
            receipt = self.window.get(receipt_id)
            if self._pointers.get(receipt.name) == receipt_id:
                # The revoked version was the active latest business time.
                # Older receipts stay openable history but are NOT re-promoted.
                self._pointers[receipt.name] = None
            return revocation

    withdraw = revoke
    revoke_receipt = revoke

    # ------------------------------------------------------------- ledger rows

    def _entry_from_receipt(
        self, receipt: Receipt, *, status: str | None = None, reason: str | None = None
    ) -> LedgerEntry:
        business_time = receipt.business_time
        if status is None:
            status = CONFIRMED if business_time else PENDING
        if reason is None and status == PENDING and not business_time:
            reason = "business_time_not_provided"
        return LedgerEntry(
            name=receipt.name,
            generation=receipt.generation,
            metageneration=receipt.metageneration,
            status=status,
            business_time=business_time,
            business_date=business_date_of(business_time),
            actual_modified_at=receipt.updated or receipt.raw_metadata.get("updated"),
            receipt_id=receipt.receipt_id,
            source=receipt.source,
            provenance=receipt.proof,
            reason=reason,
        )

    def current_rows(self) -> list[LedgerEntry]:
        """Current ledger rows for every tracked object.

        An object whose active confirmed receipt was revoked (or which never
        supplied a business time) appears as ``pending`` with its real storage
        modification time still visible.
        """
        with self._lock:
            names = set(self.window.names())
            names.update(self._pointers.keys())
            names.update(self._discovered.keys())
            rows: list[LedgerEntry] = []
            for name in sorted(names):
                pointer_id = self._pointers.get(name)
                pointer = self.window.get(pointer_id) if pointer_id else None
                if pointer is not None and not pointer.revoked:
                    rows.append(self._entry_from_receipt(pointer))
                    continue

                latest = self.window.latest_for_name(name)
                if latest is not None:
                    if latest.revoked:
                        rows.append(
                            self._entry_from_receipt(
                                latest,
                                status=PENDING,
                                reason="active_receipt_revoked_without_replacement",
                            )
                        )
                    else:
                        rows.append(
                            self._entry_from_receipt(
                                latest,
                                status=PENDING,
                                reason="not_yet_confirmed",
                            )
                        )
                    continue

                discovered = self._discovered.get(name) or {}
                rows.append(
                    LedgerEntry(
                        name=name,
                        generation=discovered.get("generation"),
                        metageneration=discovered.get("metageneration"),
                        status=PENDING,
                        actual_modified_at=discovered.get("updated"),
                        source=discovered.get("source"),
                        reason="no_received_receipt",
                    )
                )
            return rows

    def pending_objects(self) -> list[LedgerEntry]:
        return [row for row in self.current_rows() if row.status == PENDING]

    def daily_view(self, date: str | date | None = None) -> dict[str, Any]:
        """Current (unpublished) grouping of rows by declared business date."""
        rows = self.current_rows()
        if date is None:
            wanted = None
        else:
            wanted = _coerce_date(date)
        by_date: dict[str, list[dict[str, Any]]] = {}
        pending: list[dict[str, Any]] = []
        for row in rows:
            if row.status == PENDING:
                pending.append(row.to_dict())
                continue
            day = row.business_date or "unknown"
            by_date.setdefault(day, []).append(row.to_dict())
        if wanted is not None:
            return {
                "date": wanted,
                "entries": by_date.get(wanted, []),
                "pending": pending,
            }
        return {
            "generated_at": self.clock().isoformat(),
            "entries": rows and [row.to_dict() for row in rows] or [],
            "by_date": by_date,
            "pending": pending,
        }

    daily_report = daily_view
    current_report = daily_view
    report = daily_view

    # ------------------------------------------------------------- publishing

    def publish(
        self,
        date: str | date | None = None,
        *,
        actor: str | None = None,
        note: str | None = None,
        entries: Iterable[LedgerEntry] | None = None,
    ) -> DailyAccount:
        """Freeze a daily account snapshot.

        With ``date`` the account contains the confirmed rows whose declared
        business day is that date plus all currently pending rows.  Without a
        date the full current report is frozen as the latest account.
        """
        with self._lock:
            all_rows = list(entries) if entries is not None else self.current_rows()
            if date is None:
                account_date = "latest"
                selected = all_rows
            else:
                account_date = _coerce_date(date)
                selected = [
                    row
                    for row in all_rows
                    if row.status == PENDING or row.business_date == account_date
                ]
            self._account_sequence += 1
            date_accounts = self._accounts.setdefault(account_date, [])
            account = DailyAccount(
                date=account_date,
                account_id=f"ACCT-{self._account_sequence:06d}",
                revision=len(date_accounts) + 1,
                published_at=self.clock(),
                entries=tuple(selected),
                actor=actor,
                note=note,
            )
            date_accounts.append(account)
            return account

    publish_daily = publish
    publish_account = publish

    def reopen(
        self,
        date: str | date | None = None,
        *,
        revision: int | None = None,
        account_id: str | None = None,
    ) -> DailyAccount:
        """Reopen a stored published account; stored receipts are the proof."""
        with self._lock:
            if account_id is not None:
                for accounts in self._accounts.values():
                    for account in accounts:
                        if account.account_id == account_id:
                            return account
                raise AccountNotFoundError(f"Unknown account id: {account_id}")
            key = "latest" if date is None else _coerce_date(date)
            accounts = self._accounts.get(key)
            if not accounts:
                raise AccountNotFoundError(f"No published account for {key}")
            if revision is None:
                return accounts[-1]
            for account in accounts:
                if account.revision == revision:
                    return account
            raise AccountNotFoundError(
                f"Account {key} has no revision {revision} "
                f"(have {[a.revision for a in accounts]})"
            )

    open_account = reopen
    get_account = reopen

    def latest_account(self, date: str | date | None = None) -> DailyAccount | None:
        try:
            return self.reopen(date)
        except AccountNotFoundError:
            return None

    def accounts_for(self, date: str | date | None) -> list[DailyAccount]:
        key = "latest" if date is None else _coerce_date(date)
        with self._lock:
            return list(self._accounts.get(key, []))

    # ------------------------------------------------------------- queries

    def history(self, name: str) -> list[Receipt]:
        """All stored receipts for one object name, ordered by version."""
        return self.window.history(name)

    def receipts(
        self,
        *,
        name: str | None = None,
        source: str | None = None,
        generation: Any = None,
        metageneration: Any = None,
        revoked: bool | None = None,
    ) -> list[Receipt]:
        return self.window.query(
            name=name,
            source=source,
            generation=generation,
            metageneration=metageneration,
            revoked=revoked,
        )

    def updates(
        self, *, name: str | None = None, source: str | None = None
    ) -> list[Receipt]:
        """Incoming updates read strictly from real, non-revoked receipts."""
        return self.window.query(name=name, source=source, revoked=False)

    def withdrawals(self, *, name: str | None = None) -> list[Receipt]:
        """Revoked receipts (approved withdrawals) read from real records."""
        return self.window.query(name=name, revoked=True)

    def sources(self) -> list[str]:
        return sorted(
            {
                receipt.source
                for receipt in self.window.all()
                if receipt.source is not None
            }
        )

    def affected_dates(self, name: str) -> tuple[str, ...]:
        """Business dates touched by any stored version of ``name``."""
        dates = {
            business_date_of(receipt.business_time)
            for receipt in self.history(name)
            if receipt.business_time is not None
        }
        dates.discard(None)
        pointer_id = self._pointers.get(name)
        if pointer_id:
            pointer = self.window.get(pointer_id)
            day = business_date_of(pointer.business_time)
            if day:
                dates.add(day)
        return tuple(sorted(dates))

    def refresh(
        self,
        name: str | None = None,
        *,
        recheck: bool = False,
        republish_dates: bool = False,
    ) -> RefreshResult:
        """Re-check only the affected object(s) and their business dates.

        ``recheck`` performs one fresh metadata read for each active pointer of
        the targeted names.  ``republish_dates`` issues new revisions only for
        date accounts already published for the affected dates; every other
        object and date is left untouched.
        """
        names = [name] if name is not None else self.window.names()
        reads_before = self.read_count
        affected: dict[str, tuple[str, ...]] = {}
        republished: list[str] = []
        for object_name in names:
            dates = self.affected_dates(object_name)
            affected[object_name] = dates
            if recheck:
                pointer_id = self._pointers.get(object_name)
                if pointer_id:
                    self.info(self.window.get(pointer_id))
            if republish_dates:
                for day in dates:
                    if self.accounts_for(day):
                        account = self.publish(day, note="targeted refresh")
                        republished.append(account.account_id)
        return RefreshResult(
            names=tuple(names),
            affected_dates=affected,
            republished=tuple(republished),
            metadata_reads=self.read_count - reads_before,
        )


DailyReportRegistry = DailyReport
DailyLedger = DailyReport
DailyReportService = DailyReport
DailyReportManager = DailyReport

ReconciliationReceipt = Receipt
MetadataReceipt = Receipt
HandoverReceipt = Receipt
ReconciliationNotification = ReconciliationNotice
Notification = ReconciliationNotice

Confirmation = ConfirmationResult
VerificationResult = ConfirmationResult
InfoConfirmation = ConfirmationResult

LedgerRow = LedgerEntry
ReportEntry = LedgerEntry
DailyLedgerAccount = DailyAccount
PublishedAccount = DailyAccount


def build_daily_report(
    reader: ObjectInfoReader | Callable[..., dict] | None = None,
    *,
    window: HandoverWindow | None = None,
    clock: Callable[[], datetime] | None = None,
    fs: Any = None,
    filesystem: Any = None,
) -> DailyReport:
    """Convenience constructor for :class:`DailyReport`."""
    return DailyReport(
        reader=reader,
        window=window,
        clock=clock,
        fs=fs,
        filesystem=filesystem,
    )
