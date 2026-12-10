from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from .model import (
    BodyIndexDelivery,
    BodyIndexEntry,
    BodyVersion,
    DeliveryRecord,
    DigestMismatchError,
    NavigationDelivery,
    NavigationEdge,
    digest_text,
    utc_now,
)


@dataclass(frozen=True)
class NavigationState:
    seq: int
    revision: int
    edges: tuple[NavigationEdge, ...]
    record: DeliveryRecord | None = None

    def edges_for_article(self, article: str) -> tuple[NavigationEdge, ...]:
        return tuple(edge for edge in self.edges if edge.article == article)


@dataclass(frozen=True)
class BodyIndexState:
    seq: int
    entries: tuple[BodyIndexEntry, ...]

    def entry_for(self, article: str) -> BodyIndexEntry | None:
        matches = [entry for entry in self.entries if entry.article == article]
        if not matches:
            return None
        return max(matches, key=lambda entry: entry.version)

    def entry_for_version(self, article: str, version: int) -> BodyIndexEntry | None:
        for entry in self.entries:
            if entry.article == article and entry.version == version:
                return entry
        return None


class NavigationHistory:
    """Append-only navigation exchange log with monotonic snapshot application."""

    channel = "navigation-exchange"

    def __init__(self, clock: Callable[[], datetime] = utc_now) -> None:
        self._clock = clock
        self._records: list[DeliveryRecord] = []
        self._current_revision = 0
        self._current_edges: tuple[NavigationEdge, ...] = ()

    def receive(
        self,
        delivery: NavigationDelivery,
        arrived_at: datetime | None = None,
    ) -> DeliveryRecord:
        seq = len(self._records) + 1
        arrived = arrived_at or self._clock()
        applied = delivery.revision > self._current_revision
        note = ""
        if applied:
            self._current_revision = delivery.revision
            self._current_edges = tuple(delivery.edges)
        else:
            note = (
                f"stale navigation revision {delivery.revision} "
                f"cannot replace revision {self._current_revision}"
            )
        record = DeliveryRecord(
            seq=seq,
            channel=self.channel,
            arrived_at=arrived,
            revision=delivery.revision,
            payload=delivery,
            applied=applied,
            note=note,
        )
        self._records.append(record)
        return record

    @property
    def records(self) -> tuple[DeliveryRecord, ...]:
        return tuple(self._records)

    @property
    def current(self) -> NavigationState:
        return self.state_at()

    def state_at(self, seq: int | None = None) -> NavigationState:
        limit = len(self._records) if seq is None else max(0, min(seq, len(self._records)))
        revision = 0
        edges: tuple[NavigationEdge, ...] = ()
        selected_record = None
        for record in self._records[:limit]:
            delivery = record.payload
            if delivery.revision > revision:
                revision = delivery.revision
                edges = tuple(delivery.edges)
                selected_record = record
        return NavigationState(limit, revision, edges, selected_record)

    def snapshot_for_target(
        self,
        article: str,
        version: int | None = None,
        seq: int | None = None,
    ) -> NavigationState | None:
        limit = len(self._records) if seq is None else max(0, min(seq, len(self._records)))
        best_record = None
        best_key: tuple[int, int] | None = None
        for record in self._records[:limit]:
            delivery = record.payload
            matches = any(
                edge.article == article and (version is None or edge.version == version)
                for edge in delivery.edges
            )
            if not matches:
                continue
            key = (delivery.revision, record.seq)
            if best_key is None or key > best_key:
                best_key = key
                best_record = record
        if best_record is None:
            return None
        delivery = best_record.payload
        return NavigationState(
            seq=best_record.seq,
            revision=delivery.revision,
            edges=tuple(delivery.edges),
            record=best_record,
        )


class BodyIndexHistory:
    """Append-only body-index exchange log with per-article version guards."""

    channel = "body-index-exchange"

    def __init__(self, clock: Callable[[], datetime] = utc_now) -> None:
        self._clock = clock
        self._records: list[DeliveryRecord] = []

    def receive(
        self,
        delivery: BodyIndexDelivery,
        arrived_at: datetime | None = None,
    ) -> DeliveryRecord:
        seq = len(self._records) + 1
        arrived = arrived_at or self._clock()
        record = DeliveryRecord(
            seq=seq,
            channel=self.channel,
            arrived_at=arrived,
            revision=delivery.revision,
            payload=delivery,
            applied=True,
            note="index delivery recorded; per-article versions are reconciled",
        )
        self._records.append(record)
        return record

    @property
    def records(self) -> tuple[DeliveryRecord, ...]:
        return tuple(self._records)

    @property
    def current(self) -> BodyIndexState:
        return self.state_at()

    def state_at(self, seq: int | None = None) -> BodyIndexState:
        limit = len(self._records) if seq is None else max(0, min(seq, len(self._records)))
        selected: dict[str, tuple[BodyIndexEntry, tuple[int, int, int]]] = {}
        for record in self._records[:limit]:
            delivery = record.payload
            for entry in delivery.entries:
                key = (entry.version, delivery.revision, record.seq)
                previous = selected.get(entry.article)
                if previous is None or key > previous[1]:
                    selected[entry.article] = (entry, key)
        entries = tuple(item[0] for item in selected.values())
        return BodyIndexState(limit, entries)

    def find_entry(self, article: str, version: int) -> BodyIndexEntry | None:
        candidates = []
        for record in self._records:
            delivery = record.payload
            for entry in delivery.entries:
                if entry.article == article and entry.version == version:
                    candidates.append(((delivery.revision, record.seq), entry))
        if not candidates:
            return None
        return max(candidates, key=lambda item: item[0])[1]


class BodyStore:
    """Immutable exact body content keyed by article and version."""

    def __init__(self) -> None:
        self._bodies: dict[tuple[str, int], BodyVersion] = {}

    def put(
        self,
        article: str,
        version: int,
        text: str,
        *,
        digest: str | None = None,
        location: str | None = None,
        column: str | None = None,
    ) -> BodyVersion:
        actual_digest = digest_text(text)
        if digest is not None and digest != actual_digest:
            raise DigestMismatchError(
                f"body digest for {article} v{version} does not match index"
            )
        key = (article, version)
        existing = self._bodies.get(key)
        if existing is not None and existing.text != text:
            raise DigestMismatchError(f"{article} v{version} already has immutable body content")
        body = BodyVersion(
            article=article,
            version=version,
            text=text,
            digest=actual_digest,
            location=location,
            column=column,
        )
        self._bodies[key] = body
        return body

    def get(self, article: str, version: int) -> BodyVersion | None:
        return self._bodies.get((article, version))

    def require(self, article: str, version: int) -> BodyVersion:
        body = self.get(article, version)
        if body is None:
            raise KeyError(f"missing exact body for {article} v{version}")
        return body

    def has_exact_index(self, entry: BodyIndexEntry) -> bool:
        body = self.get(entry.article, entry.version)
        return body is not None and body.digest == entry.digest
