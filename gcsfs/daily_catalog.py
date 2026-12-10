"""
Daily object catalogs, confirmation reports and notification traces for GCS.

This module solves a bookkeeping problem that is distinct from raw object
storage: the same object path can carry different *generations* over time,
each generation can be published under a business attribution (for example a
GCS region) that is later corrected, and notifications about old generations
can be re-delivered.  Four facts must stay independently auditable:

1. The directory for a given day shows only the object generations that are
   actually present in the bucket on that day.  Re-sent notifications about
   old generations leave a receipt but never put old content back into a
   current directory.
2. A daily report, once published, is frozen: re-opening it returns the exact
   attributions and metadata that were confirmed on that day.
3. The same historical day can be *recomputed* against the newest evidence,
   producing a corrected view without mutating the frozen report.
4. Every result can be opened down to the exact object bytes and metadata
   record it used.  When two generations happen to hold identical bytes, the
   bytes are stored once and addressed by content digest, while per-version
   receipts still distinguish the generations.

The implementation is storage-backend agnostic: :class:`ContentAddressedStore`
is an in-memory blob store by default but only needs ``put``/``get``/``contains``
semantics to be swapped for GCS-backed storage.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Dict, List, Optional, Tuple


class CatalogError(KeyError):
    """Raised when a requested catalog, report or stored blob is missing."""


class ContentAddressedStore:
    """Stores opaque bytes once, keyed by their SHA-256 content digest.

    Two generations whose payloads are byte-identical therefore share a single
    stored blob while keeping distinct version receipts on the catalog side.
    """

    def __init__(self):
        self._blobs: Dict[str, bytes] = {}

    @staticmethod
    def digest_of(content: bytes) -> str:
        return hashlib.sha256(content).hexdigest()

    def put(self, content: bytes) -> str:
        """Store ``content`` if new and return its content digest."""
        digest = self.digest_of(content)
        self._blobs.setdefault(digest, content)
        return digest

    def get(self, digest: str) -> bytes:
        try:
            return self._blobs[digest]
        except KeyError:
            raise CatalogError(f"No stored content for digest {digest!r}.")

    def contains(self, digest: str) -> bool:
        return digest in self._blobs

    def __len__(self) -> int:
        return len(self._blobs)


@dataclass(frozen=True)
class MetadataRecord:
    """An immutable business-attribution approval for one object generation.

    Approvals are keyed by the ``(path, generation)`` pair because a newer
    generation can carry a different attribution and an old generation can be
    re-attributed without affecting the current one.
    """

    metadata_id: str
    path: str
    generation: str
    region: str
    approved_at: date
    source: str

    def as_dict(self) -> dict:
        return {
            "metadata_id": self.metadata_id,
            "path": self.path,
            "generation": self.generation,
            "region": self.region,
            "approved_at": self.approved_at.isoformat(),
            "source": self.source,
        }


@dataclass(frozen=True)
class ObjectVersion:
    """One generation of an object path as observed in a daily directory."""

    path: str
    generation: str
    region: str
    metadata_id: str
    body_digest: str


@dataclass(frozen=True)
class ReportEntry:
    """A single frozen line item of a daily confirmation report."""

    path: str
    generation: str
    region: str
    metadata_id: str
    body_digest: str


@dataclass(frozen=True)
class Report:
    """An immutable daily report with a verification receipt per entry."""

    report_day: date
    published_at: datetime
    entries: Tuple[ReportEntry, ...]
    receipt_id: str

    def entry_for(self, path: str) -> ReportEntry:
        for entry in self.entries:
            if entry.path == path:
                return entry
        raise CatalogError(
            f"Path {path!r} is not part of the report for {self.report_day}."
        )

    def receipt(self) -> Dict[str, Dict[str, str]]:
        """Return the per-version receipt: path -> generation and body digest."""
        return {
            entry.path: {
                "generation": entry.generation,
                "body_digest": entry.body_digest,
                "metadata_id": entry.metadata_id,
                "region": entry.region,
            }
            for entry in self.entries
        }


@dataclass(frozen=True)
class NotificationReceipt:
    """A trace record for one notification delivery.

    Re-deliveries of the same notification get their own receipt (so the
    reception trail is preserved) but point at the first receipt through
    ``duplicate_of`` and never modify the object directory.
    """

    receipt_id: str
    notification_id: str
    path: str
    generation: str
    received_at: datetime
    body_digest: str
    duplicate_of: Optional[str] = None


@dataclass
class DailyCatalog:
    """Append-only catalog of daily directories, reports and notifications.

    Parameters
    ----------
    blob_store:
        The content-addressed store used for object and notification bodies.
        Defaults to a new in-memory store.
    clock:
        Zero-argument callable returning the current ``datetime``.  Override
        it in tests for deterministic dates.
    id_suffixer:
        Zero-argument callable producing unique id suffixes.  Defaults to a
        monotonic counter so ids stay readable and deterministic in tests.
    """

    blob_store: ContentAddressedStore = field(default_factory=ContentAddressedStore)
    clock: callable = datetime.now
    _id_suffixer: Optional[callable] = None

    def __post_init__(self):
        # Metadata approvals keyed by (path, generation), in arrival order.
        self._metadata: Dict[Tuple[str, str], List[MetadataRecord]] = {}
        # Directories: day -> path -> the single generation present that day.
        self._directory: Dict[date, Dict[str, ObjectVersion]] = {}
        # Frozen published reports keyed by report day.
        self._reports: Dict[date, Report] = {}
        # Append-only notification receipts, keyed by notification id.
        self._notifications: Dict[str, List[NotificationReceipt]] = {}
        # Generation index: (path, generation) -> ObjectVersion.
        self._versions: Dict[Tuple[str, str], ObjectVersion] = {}
        counter = {"value": 0}

        def suffixer():
            counter["value"] += 1
            return str(counter["value"])

        if self._id_suffixer is None:
            self._id_suffixer = suffixer

    # ------------------------------------------------------------------
    # Metadata approvals
    # ------------------------------------------------------------------
    def register_metadata(
        self,
        path: str,
        generation: str,
        region: str,
        approved_at: Optional[date] = None,
        source: str = "metadata-approval",
    ) -> str:
        """Record a business-attribution approval for one object generation.

        Approvals are immutable; a correction is simply a new approval for the
        same ``(path, generation)`` pair with a later ``approved_at`` date.
        Returns the new metadata record id.
        """
        approved_at = approved_at or self.clock().date()
        record = MetadataRecord(
            metadata_id=f"meta-{self._id_suffixer()}",
            path=path,
            generation=generation,
            region=region,
            approved_at=approved_at,
            source=source,
        )
        self._metadata.setdefault((path, generation), []).append(record)
        return record.metadata_id

    def open_metadata(self, metadata_id: str) -> MetadataRecord:
        for records in self._metadata.values():
            for record in records:
                if record.metadata_id == metadata_id:
                    return record
        raise CatalogError(f"Unknown metadata record {metadata_id!r}.")

    def metadata_for(
        self, path: str, generation: str, as_of: Optional[date] = None
    ) -> MetadataRecord:
        """Return the latest approval for a generation effective on ``as_of``.

        With ``as_of=None`` the newest approval on record is used, which is
        what historical re-computation relies on.
        """
        records = list(self._metadata.get((path, generation), []))
        if as_of is not None:
            records = [record for record in records if record.approved_at <= as_of]
        if not records:
            raise CatalogError(
                f"No metadata approval for {path!r} generation {generation!r}"
                + ("" if as_of is None else f" as of {as_of}")
                + "."
            )
        return max(records, key=lambda record: record.approved_at)

    # ------------------------------------------------------------------
    # Daily directory
    # ------------------------------------------------------------------
    def present_object(
        self,
        day: date,
        path: str,
        generation: str,
        body: bytes,
        metadata_id: Optional[str] = None,
    ) -> ObjectVersion:
        """Record that generation ``generation`` of ``path`` exists on ``day``.

        The directory for a day holds at most one generation per path, so
        re-recording a path on the same day replaces that day's entry.  The
        attribution is taken from ``metadata_id`` when given, otherwise from
        the latest metadata approval effective on ``day``.
        """
        body_digest = self.blob_store.put(body)
        if metadata_id is None:
            metadata = self.metadata_for(path, generation, as_of=day)
            metadata_id = metadata.metadata_id
        metadata = self.open_metadata(metadata_id)
        if (metadata.path, metadata.generation) != (path, generation):
            raise CatalogError(
                f"Metadata {metadata_id!r} belongs to "
                f"{metadata.path!r} generation {metadata.generation!r}, "
                f"not {path!r} generation {generation!r}."
            )
        version = ObjectVersion(
            path=path,
            generation=generation,
            region=metadata.region,
            metadata_id=metadata_id,
            body_digest=body_digest,
        )
        self._directory.setdefault(day, {})[path] = version
        self._versions[(path, generation)] = version
        return version

    def list_catalog(self, day: date) -> List[ObjectVersion]:
        """Return the object generations actually present on ``day``."""
        return list(self._directory.get(day, {}).values())

    def open_version(self, path: str, generation: str) -> bytes:
        """Open the exact bytes confirmed for a specific object generation."""
        try:
            version = self._versions[(path, generation)]
        except KeyError:
            raise CatalogError(
                f"Unknown generation {generation!r} for path {path!r}."
            )
        return self.blob_store.get(version.body_digest)

    def version_receipt(self, path: str, generation: str) -> ObjectVersion:
        try:
            return self._versions[(path, generation)]
        except KeyError:
            raise CatalogError(
                f"Unknown generation {generation!r} for path {path!r}."
            )

    # ------------------------------------------------------------------
    # Notification trace
    # ------------------------------------------------------------------
    def ingest_notification(
        self,
        notification_id: str,
        path: str,
        generation: str,
        body: bytes,
        received_at: Optional[datetime] = None,
    ) -> NotificationReceipt:
        """Log a received notification without touching any directory.

        A re-delivery (same ``notification_id``) produces another receipt
        marked with ``duplicate_of`` and the shared body digest, but the
        referenced generation is not re-added to a current directory.
        """
        received_at = received_at or self.clock()
        body_digest = self.blob_store.put(body)
        prior = self._notifications.get(notification_id, [])
        receipt = NotificationReceipt(
            receipt_id=f"ntf-{self._id_suffixer()}",
            notification_id=notification_id,
            path=path,
            generation=generation,
            received_at=received_at,
            body_digest=body_digest,
            duplicate_of=prior[0].receipt_id if prior else None,
        )
        self._notifications.setdefault(notification_id, []).append(receipt)
        return receipt

    def notification_trace(
        self,
        notification_id: Optional[str] = None,
        path: Optional[str] = None,
    ) -> List[NotificationReceipt]:
        """Return reception receipts, optionally filtered by id or path."""
        receipts: List[NotificationReceipt] = []
        for receipts_for_id in self._notifications.values():
            receipts.extend(receipts_for_id)
        if notification_id is not None:
            receipts = [r for r in receipts if r.notification_id == notification_id]
        if path is not None:
            receipts = [r for r in receipts if r.path == path]
        return sorted(receipts, key=lambda receipt: receipt.received_at)

    def open_notification_body(self, receipt_id: str) -> bytes:
        for receipts in self._notifications.values():
            for receipt in receipts:
                if receipt.receipt_id == receipt_id:
                    return self.blob_store.get(receipt.body_digest)
        raise CatalogError(f"Unknown notification receipt {receipt_id!r}.")

    # ------------------------------------------------------------------
    # Daily reports: frozen publish and as-of recomputation
    # ------------------------------------------------------------------
    def publish_report(self, day: date) -> Report:
        """Freeze the confirmed directory of ``day`` into an immutable report.

        Attributions come from the metadata approvals that were effective on
        ``day`` at publish time.  Re-publishing the same day is rejected so a
        historical report can never be silently overwritten.
        """
        if day in self._reports:
            raise CatalogError(f"Report for {day} is already published and frozen.")
        entries = tuple(
            ReportEntry(
                path=version.path,
                generation=version.generation,
                region=self.metadata_for(
                    version.path, version.generation, as_of=day
                ).region,
                metadata_id=self.metadata_for(
                    version.path, version.generation, as_of=day
                ).metadata_id,
                body_digest=version.body_digest,
            )
            for version in sorted(self._directory.get(day, {}).values(),
                                  key=lambda version: version.path)
        )
        report = Report(
            report_day=day,
            published_at=self.clock(),
            entries=entries,
            receipt_id=f"rpt-{self._id_suffixer()}",
        )
        self._reports[day] = report
        return report

    def open_report(self, day: date) -> Report:
        """Open the frozen report exactly as originally confirmed."""
        try:
            return self._reports[day]
        except KeyError:
            raise CatalogError(f"No published report for {day}.")

    def recompute_report(
        self, day: date, as_of: Optional[date] = None
    ) -> Report:
        """Re-evaluate historical day ``day`` against the newest evidence.

        The object generations present on ``day`` are kept, but each
        attribution is resolved against the latest metadata approval (or the
        latest one effective on ``as_of`` when provided).  The frozen report
        for ``day`` is never modified; a fresh, separately receipted report is
        returned.
        """
        if day not in self._directory:
            raise CatalogError(f"No catalog directory recorded for {day}.")
        as_of = as_of or self.clock().date()
        entries = tuple(
            ReportEntry(
                path=version.path,
                generation=version.generation,
                region=self.metadata_for(
                    version.path, version.generation, as_of=as_of
                ).region,
                metadata_id=self.metadata_for(
                    version.path, version.generation, as_of=as_of
                ).metadata_id,
                body_digest=version.body_digest,
            )
            for version in sorted(self._directory[day].values(),
                                  key=lambda version: version.path)
        )
        return Report(
            report_day=day,
            published_at=self.clock(),
            entries=entries,
            receipt_id=f"rpt-recomputed-{self._id_suffixer()}",
        )

    def open_report_body(self, day: date, path: str) -> bytes:
        """Open the exact object bytes referenced by a frozen report entry."""
        entry = self.open_report(day).entry_for(path)
        return self.blob_store.get(entry.body_digest)

    def open_report_metadata(self, day: date, path: str) -> MetadataRecord:
        """Open the exact metadata record referenced by a frozen report entry."""
        entry = self.open_report(day).entry_for(path)
        return self.open_metadata(entry.metadata_id)

    def verify_report(self, day: date) -> bool:
        """Check every receipt of a frozen report against stored evidence.

        Confirms that each entry's body digest still resolves to stored bytes,
        the bytes hash back to that digest, and the referenced metadata record
        still exists with the report's recorded attribution.
        """
        report = self.open_report(day)
        for entry in report.entries:
            if not self.blob_store.contains(entry.body_digest):
                return False
            content = self.blob_store.get(entry.body_digest)
            if self.blob_store.digest_of(content) != entry.body_digest:
                return False
            metadata = self.open_metadata(entry.metadata_id)
            if metadata.region != entry.region:
                return False
        return True
