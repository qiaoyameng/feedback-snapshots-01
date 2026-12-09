"""Contract types for the consistent store inventory read model.

The inventory page reads, for one shop, the exact filtered total together
with the first two preview pages.  Every value in that result must be
provably served from one read version (a MongoDB snapshot timestamp).
When that version cannot be established or verified, the caller receives an
explicit *evidence unavailable* outcome instead of a mixed total/preview
pair; a proven zero-match shop is reported as *empty*.

The types in this module are transport-agnostic: the in-memory read port
used by the offline tests and the PyMongo read port used against a real
MongoDB both produce the same :class:`VersionToken`, :class:`PagePreview`
and :class:`InventorySnapshot` values.
"""

from __future__ import annotations

import base64
import enum
import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from bson.timestamp import Timestamp

if TYPE_CHECKING:
    from collections.abc import Mapping

#: Default page size for the inventory preview.
DEFAULT_PAGE_SIZE = 20

#: The non-unique business sort value described by the scenario.  Rows that
#: share this value are broken ties with the unique ``_id`` field.
DEFAULT_SORT_FIELD = "sort_rank"

#: Fields rendered by the inventory preview.  The large product body fields
#: (``body`` / ``description`` / rich content blobs) are deliberately absent.
DEFAULT_DISPLAY_FIELDS: tuple[str, ...] = (
    "_id",
    "shop_id",
    "title",
    "sort_rank",
    "price",
    "status",
)

#: Large fields that the legacy integration used to transfer even though the
#: preview never displays them.
HEAVY_FIELDS: tuple[str, ...] = ("body", "description", "rich_content", "attributes_blob")


class ConsistencyStatus(str, enum.Enum):
    """Tagged outcome of a together-read inventory snapshot.

    ``CONSISTENT`` means the same issued version was proven for the count and
    every page and at least one row matched.  ``EMPTY`` means the same proof
    held and the filtered set is genuinely empty.  ``EVIDENCE_UNAVAILABLE``
    means the consistent view could not be established or verified; the
    attached :class:`EvidenceGap` explains why and the result must not be
    rendered as a partial inventory answer.
    """

    CONSISTENT = "consistent"
    EMPTY = "empty"
    EVIDENCE_UNAVAILABLE = "evidence_unavailable"


class EvidenceReason(str, enum.Enum):
    """Machine-readable reasons why a same-version view is missing."""

    SNAPSHOT_EXPIRED = "snapshot_expired"
    SNAPSHOT_UNSUPPORTED = "snapshot_unsupported"
    TRANSPORT = "transport"
    VERSION_MISMATCH = "version_mismatch"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class VersionToken:
    """An issued read version.

    For a real MongoDB deployment ``timestamp`` is the server-returned
    ``atClusterTime`` snapshot point (the proof that all reads share a
    version).  The in-memory port uses ``sequence`` as its MVCC version.
    ``session_id`` optionally records the driver session identifier that
    pinned the reads.
    """

    timestamp: Timestamp | None = None
    sequence: int | None = None
    session_id: Mapping[str, Any] | None = None
    origin: str = "server-atClusterTime"

    def is_proven(self) -> bool:
        """Return ``True`` if the token carries a server/port version point."""
        return self.timestamp is not None or self.sequence is not None

    def same_version(self, other: VersionToken | str | None) -> bool:
        """Return whether two tokens name the same read version."""
        if other is None:
            return False
        if isinstance(other, str):
            try:
                other = VersionToken.decode(other)
            except (ValueError, json.JSONDecodeError):
                return False
        if self.timestamp is not None and other.timestamp is not None:
            return (self.timestamp.time, self.timestamp.inc) == (
                other.timestamp.time,
                other.timestamp.inc,
            )
        if self.sequence is not None and other.sequence is not None:
            return self.sequence == other.sequence
        return False

    def encode(self) -> str:
        """Serialize the token to an opaque, URL-safe issued-version handle."""
        payload = {
            "t": (
                [self.timestamp.time, self.timestamp.inc] if self.timestamp is not None else None
            ),
            "s": self.sequence,
            "o": self.origin,
        }
        raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        return "invv1." + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    @classmethod
    def decode(cls, handle: str) -> VersionToken:
        """Decode a handle produced by :meth:`encode`."""
        if not handle.startswith("invv1."):
            raise ValueError(f"not an inventory version handle: {handle[:16]!r}")
        encoded = handle[len("invv1.") :]
        padding = "=" * (-len(encoded) % 4)
        payload = json.loads(base64.urlsafe_b64decode(encoded + padding))
        ts_pair = payload.get("t")
        timestamp = Timestamp(ts_pair[0], ts_pair[1]) if ts_pair else None
        return cls(
            timestamp=timestamp,
            sequence=payload.get("s"),
            origin=payload.get("o", "issued-handle"),
        )


@dataclass
class OpBytes:
    """Byte accounting for one read-port operation.

    ``request_bytes`` is the encoded command/request size, ``response_bytes``
    the encoded reply payload observed on the read port and
    ``decoded_bytes`` the total BSON size of the decoded result documents
    (the bytes the decoder consumes).  For a cursor drained with ``getMore``
    the adapter aggregates every round trip into one record.
    """

    label: str
    request_bytes: int = 0
    response_bytes: int = 0
    decoded_bytes: int = 0
    documents: int = 0

    @property
    def read_and_decoded_bytes(self) -> int:
        """Combined wire-reply and decoded-document byte volume."""
        return self.response_bytes + self.decoded_bytes

    def as_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "request_bytes": self.request_bytes,
            "response_bytes": self.response_bytes,
            "decoded_bytes": self.decoded_bytes,
            "read_and_decoded_bytes": self.read_and_decoded_bytes,
            "documents": self.documents,
        }


@dataclass
class ByteReport:
    """Aggregated byte accounting for one flow or benchmark workload."""

    records: list[OpBytes] = field(default_factory=list)

    def add(self, record: OpBytes | None) -> None:
        if record is not None:
            self.records.append(record)

    @property
    def request_bytes(self) -> int:
        return sum(record.request_bytes for record in self.records)

    @property
    def response_bytes(self) -> int:
        return sum(record.response_bytes for record in self.records)

    @property
    def decoded_bytes(self) -> int:
        return sum(record.decoded_bytes for record in self.records)

    @property
    def read_and_decoded_bytes(self) -> int:
        return sum(record.read_and_decoded_bytes for record in self.records)

    @property
    def document_count(self) -> int:
        return sum(record.documents for record in self.records)

    def as_dict(self) -> dict[str, int]:
        return {
            "queries": len(self.records),
            "request_bytes": self.request_bytes,
            "response_bytes": self.response_bytes,
            "decoded_bytes": self.decoded_bytes,
            "read_and_decoded_bytes": self.read_and_decoded_bytes,
            "documents": self.document_count,
        }

    @staticmethod
    def ratio(narrow: ByteReport | int, baseline: ByteReport | int) -> float:
        """Return ``narrow / baseline`` for the read-and-decoded byte metric."""
        narrow_bytes = narrow.read_and_decoded_bytes if isinstance(narrow, ByteReport) else narrow
        baseline_bytes = (
            baseline.read_and_decoded_bytes if isinstance(baseline, ByteReport) else baseline
        )
        if baseline_bytes <= 0:
            raise ValueError("baseline byte volume must be positive")
        return narrow_bytes / baseline_bytes


@dataclass
class EvidenceGap:
    """Structured description of why a provable same-version view is missing."""

    reason: EvidenceReason
    message: str
    operation: str = ""
    code: int | str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "reason": self.reason.value,
            "message": self.message,
            "operation": self.operation,
            "code": self.code,
        }


@dataclass
class PagePreview:
    """One stable, narrowly projected preview page served at a version."""

    shop_id: str
    page: int
    page_size: int
    items: list[dict[str, Any]]
    version: VersionToken
    sort: list[tuple[str, int]]
    projection: tuple[str, ...]
    bytes: OpBytes | None = None

    @property
    def ids(self) -> list[Any]:
        return [item.get("_id") for item in self.items]


@dataclass
class InventorySnapshot:
    """The together-read result for one shop: exact total plus first pages.

    On :attr:`status` ``EVIDENCE_UNAVAILABLE``, ``total`` is ``None`` and
    :attr:`pages` is empty: a caller must branch on :attr:`status` before
    rendering.  On ``EMPTY`` the total is ``0`` and the version token is a
    real proof that the shop had no matching products at that version.
    """

    shop_id: str
    filter: dict[str, Any]
    total: int | None
    pages: tuple[PagePreview, ...]
    version: VersionToken | None
    status: ConsistencyStatus
    byte_report: ByteReport
    evidence: EvidenceGap | None = None
    issued_handle: str | None = None

    @property
    def items(self) -> list[dict[str, Any]]:
        """All rows across the returned pages in page order."""
        items: list[dict[str, Any]] = []
        for page in self.pages:
            items.extend(page.items)
        return items

    @property
    def is_empty(self) -> bool:
        return self.status is ConsistencyStatus.EMPTY

    @property
    def is_consistent(self) -> bool:
        return self.status is ConsistencyStatus.CONSISTENT

    @property
    def evidence_missing(self) -> bool:
        return self.status is ConsistencyStatus.EVIDENCE_UNAVAILABLE

    def raise_if_evidence_missing(self) -> None:
        """Raise :class:`~inventory.errors.ConsistencyEvidenceUnavailable`."""
        if self.status is ConsistencyStatus.EVIDENCE_UNAVAILABLE and self.evidence is not None:
            from inventory.errors import ConsistencyEvidenceUnavailable

            raise ConsistencyEvidenceUnavailable(self.evidence)

    def summary(self) -> dict[str, Any]:
        return {
            "shop_id": self.shop_id,
            "status": self.status.value,
            "total": self.total,
            "pages": [
                {"page": page.page, "count": len(page.items), "ids": page.ids}
                for page in self.pages
            ],
            "version": self.version.encode() if self.version is not None else None,
            "issued_handle": self.issued_handle,
            "evidence": self.evidence.as_dict() if self.evidence is not None else None,
            "bytes": self.byte_report.as_dict(),
        }


@dataclass
class EstimateReport:
    """The unfiltered dashboard estimate under its loose contract.

    ``estimated_document_count`` is metadata-backed and approximate; it is
    never the exact filtered total used by the inventory page.
    """

    estimated_total: int
    method: str = "estimated_document_count"
    scope: str = "unfiltered"
    contract: str = "approximate-metadata; may differ from an exact count"
    bytes: OpBytes | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "estimated_total": self.estimated_total,
            "method": self.method,
            "scope": self.scope,
            "contract": self.contract,
            "bytes": self.bytes.as_dict() if self.bytes is not None else None,
        }
