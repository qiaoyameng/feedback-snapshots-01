"""Ledger engine for supplier price-catalog publications."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from enum import Enum
from typing import Mapping, Sequence


class FeedKind(Enum):
    """How complete a feed file is.

    Partial feeds (incremental and half-page) can never remove items just
    because an item is missing from them. A full feed may remove missing
    items only when absence revocation has been authorized for that feed.
    """

    INCREMENTAL = "incremental"
    HALF_PAGE = "half_page"
    FULL = "full"

    @property
    def is_partial(self) -> bool:
        return self is not FeedKind.FULL


class DayKind(Enum):
    WORKDAY = "workday"
    WEEKEND = "weekend"


class EventKind(Enum):
    FEED_INGESTED = "feed_ingested"
    ITEM_UPSERTED = "item_upserted"
    ABSENCE_IGNORED_PARTIAL = "absence_ignored_partial"
    REVOCATION_SKIPPED_UNAUTHORIZED = "revocation_skipped_unauthorized"
    ITEM_REVOKED = "item_revoked"
    CORRECTION_SIGNED = "correction_signed"
    CORRECTION_CANCELLED = "correction_cancelled"
    PUBLISHED = "published"


@dataclass(frozen=True)
class PriceSet:
    """The two columns printed together on a catalog page."""

    formal: Decimal
    trial: Decimal


@dataclass(frozen=True)
class FeedItem:
    code: str
    prices: Mapping[DayKind, PriceSet]


@dataclass(frozen=True)
class FeedFile:
    feed_id: str
    kind: FeedKind
    received_on: date
    items: Sequence[FeedItem]
    authorize_absence_revocation: bool = False
    note: str = ""


@dataclass(frozen=True)
class ManualCorrection:
    """A standalone finance-signed correction overriding one formal price."""

    correction_id: str
    code: str
    day_kind: DayKind
    price: Decimal
    signed_on: date
    basis: str
    cancelled_on: date | None = None

    def active_on(self, on_date: date) -> bool:
        if self.signed_on > on_date:
            return False
        return self.cancelled_on is None or self.cancelled_on > on_date


@dataclass(frozen=True)
class EvidenceRef:
    """Pointer to the feed or correction backing a published value."""

    kind: str
    ref_id: str
    description: str


@dataclass(frozen=True)
class PublishedRow:
    code: str
    day_kind: DayKind
    formal: Decimal
    trial: Decimal
    adopted_column: str
    correction_id: str | None
    evidence: tuple[EvidenceRef, ...]


@dataclass(frozen=True)
class Publication:
    release_id: str
    on_date: date
    day_kind: DayKind
    rows: tuple[PublishedRow, ...]
    evidence: tuple[EvidenceRef, ...]

    def codes(self) -> tuple[str, ...]:
        return tuple(row.code for row in self.rows)

    def row(self, code: str) -> PublishedRow:
        for row in self.rows:
            if row.code == code:
                return row
        raise KeyError(f"{code} is not on release {self.release_id}")

    def contains(self, code: str) -> bool:
        return any(row.code == code for row in self.rows)


@dataclass(frozen=True)
class LedgerEvent:
    kind: EventKind
    on_date: date
    message: str
    ref_id: str | None = None


@dataclass
class CatalogLedger:
    """Accumulates feeds and corrections and emits immutable publications."""

    _state: dict[str, dict[DayKind, PriceSet]] = field(default_factory=dict)
    _item_source: dict[str, str] = field(default_factory=dict)
    _feeds: dict[str, FeedFile] = field(default_factory=dict)
    _corrections: dict[str, ManualCorrection] = field(default_factory=dict)
    _publications: list[Publication] = field(default_factory=list)
    _events: list[LedgerEvent] = field(default_factory=list)

    @property
    def events(self) -> tuple[LedgerEvent, ...]:
        return tuple(self._events)

    @property
    def publications(self) -> tuple[Publication, ...]:
        return tuple(self._publications)

    @property
    def feeds(self) -> Mapping[str, FeedFile]:
        return dict(self._feeds)

    @property
    def corrections(self) -> Mapping[str, ManualCorrection]:
        return dict(self._corrections)

    def active_codes(self) -> tuple[str, ...]:
        return tuple(sorted(self._state))

    def ingest(self, feed: FeedFile) -> tuple[LedgerEvent, ...]:
        if feed.feed_id in self._feeds:
            raise ValueError(f"feed {feed.feed_id} already ingested")
        new_events: list[LedgerEvent] = []
        self._feeds[feed.feed_id] = feed
        new_events.append(
            LedgerEvent(
                EventKind.FEED_INGESTED,
                feed.received_on,
                f"{feed.kind.value} feed {feed.feed_id} ingested "
                f"({len(feed.items)} items)",
                feed.feed_id,
            )
        )

        incoming = {item.code: item for item in feed.items}
        for code, item in incoming.items():
            slot = self._state.setdefault(code, {})
            for day_kind, prices in item.prices.items():
                slot[day_kind] = prices
            self._item_source[code] = feed.feed_id
            new_events.append(
                LedgerEvent(
                    EventKind.ITEM_UPSERTED,
                    feed.received_on,
                    f"{code} upserted by {feed.feed_id}",
                    feed.feed_id,
                )
            )

        missing = tuple(code for code in sorted(self._state) if code not in incoming)
        if missing:
            new_events.extend(self._apply_absence_policy(feed, missing))
        self._events.extend(new_events)
        return tuple(new_events)

    def _apply_absence_policy(
        self, feed: FeedFile, missing: Sequence[str]
    ) -> list[LedgerEvent]:
        events: list[LedgerEvent] = []
        if feed.kind.is_partial:
            for code in missing:
                events.append(
                    LedgerEvent(
                        EventKind.ABSENCE_IGNORED_PARTIAL,
                        feed.received_on,
                        f"{code} absent from partial feed {feed.feed_id}; "
                        "no revocation (partial feeds cannot remove items)",
                        feed.feed_id,
                    )
                )
            return events

        if not feed.authorize_absence_revocation:
            for code in missing:
                events.append(
                    LedgerEvent(
                        EventKind.REVOCATION_SKIPPED_UNAUTHORIZED,
                        feed.received_on,
                        f"{code} absent from full feed {feed.feed_id} but absence "
                        "revocation was not authorized; item retained",
                        feed.feed_id,
                    )
                )
            return events

        for code in missing:
            del self._state[code]
            self._item_source.pop(code, None)
            events.append(
                LedgerEvent(
                    EventKind.ITEM_REVOKED,
                    feed.received_on,
                    f"{code} revoked via authorized absence in full feed "
                    f"{feed.feed_id}",
                    feed.feed_id,
                )
            )
        return events

    def sign_correction(
        self,
        correction_id: str,
        code: str,
        day_kind: DayKind,
        price: Decimal,
        signed_on: date,
        basis: str,
    ) -> ManualCorrection:
        if correction_id in self._corrections:
            raise ValueError(f"correction {correction_id} already exists")
        correction = ManualCorrection(
            correction_id=correction_id,
            code=code,
            day_kind=day_kind,
            price=price,
            signed_on=signed_on,
            basis=basis,
        )
        self._corrections[correction_id] = correction
        self._events.append(
            LedgerEvent(
                EventKind.CORRECTION_SIGNED,
                signed_on,
                f"correction {correction_id} signed: {code} "
                f"{day_kind.value} formal -> {price}",
                correction_id,
            )
        )
        return correction

    def cancel_correction(self, correction_id: str, on_date: date) -> None:
        correction = self._corrections[correction_id]
        if correction.cancelled_on is not None:
            raise ValueError(f"correction {correction_id} already cancelled")
        self._corrections[correction_id] = ManualCorrection(
            correction_id=correction.correction_id,
            code=correction.code,
            day_kind=correction.day_kind,
            price=correction.price,
            signed_on=correction.signed_on,
            basis=correction.basis,
            cancelled_on=on_date,
        )
        self._events.append(
            LedgerEvent(
                EventKind.CORRECTION_CANCELLED,
                on_date,
                f"correction {correction_id} cancelled",
                correction_id,
            )
        )

    def _active_corrections(self, on_date: date) -> dict[tuple[str, DayKind], ManualCorrection]:
        return {
            (correction.code, correction.day_kind): correction
            for correction in self._corrections.values()
            if correction.active_on(on_date)
        }

    def publish(
        self, release_id: str, on_date: date, day_kind: DayKind
    ) -> Publication:
        if any(pub.release_id == release_id for pub in self._publications):
            raise ValueError(f"release {release_id} already published")
        active_corrections = self._active_corrections(on_date)
        rows: list[PublishedRow] = []
        evidence: dict[tuple[str, str], EvidenceRef] = {}

        for code in sorted(self._state):
            prices = self._state[code].get(day_kind)
            if prices is None:
                continue
            row_evidence: list[EvidenceRef] = []
            source_feed = self._item_source.get(code)
            if source_feed is not None:
                ref = EvidenceRef(
                    "feed",
                    source_feed,
                    f"supplier feed {source_feed} supplies formal/trial columns",
                )
                row_evidence.append(ref)
                evidence[(ref.kind, ref.ref_id)] = ref

            correction = active_corrections.get((code, day_kind))
            formal = prices.formal
            correction_id = None
            if correction is not None:
                formal = correction.price
                correction_id = correction.correction_id
                ref = EvidenceRef(
                    "correction",
                    correction.correction_id,
                    f"signed correction {correction.correction_id}: "
                    f"{correction.basis}",
                )
                row_evidence.append(ref)
                evidence[(ref.kind, ref.ref_id)] = ref

            rows.append(
                PublishedRow(
                    code=code,
                    day_kind=day_kind,
                    formal=formal,
                    trial=prices.trial,
                    adopted_column="formal",
                    correction_id=correction_id,
                    evidence=tuple(row_evidence),
                )
            )

        publication = Publication(
            release_id=release_id,
            on_date=on_date,
            day_kind=day_kind,
            rows=tuple(rows),
            evidence=tuple(evidence.values()),
        )
        self._publications.append(publication)
        self._events.append(
            LedgerEvent(
                EventKind.PUBLISHED,
                on_date,
                f"release {release_id} published for {day_kind.value} "
                f"with {len(rows)} rows",
                release_id,
            )
        )
        return publication

    def release_where_left(self, code: str) -> str | None:
        """First release in which a previously present code no longer appears."""
        seen_present = False
        for publication in self._publications:
            if publication.contains(code):
                seen_present = True
            elif seen_present:
                return publication.release_id
        return None
