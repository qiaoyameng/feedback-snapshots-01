"""Subscription archive migration helpers.

The archive state tracks catalog rows, revisions, scan receipts, and
watermarks.  Watermarks come from *confirmed scan coverage*, never from entry
dates.  Entry dates are only used as evidence for a single entry's version.

A round receipt records the source, the round's start and end timestamps,
the verifiable segment list, and the tail page that actually arrived.  If a
segment is missing, the watermark only advances to the last contiguous,
confirmed position.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Iterable

from .datetimes import _parse_date
from .util import FeedParserDict

UTC = timezone.utc


class UpdatedProvenance(str, Enum):
    """Where the updated date in an entry came from."""

    EXPLICIT = "explicit_updated"
    PUBLISHED_FALLBACK = "published_fallback"
    NONE = "none"


class RoundKind(str, Enum):
    BACKFILL = "backfill"
    INCREMENTAL = "incremental"


class RowStatus(str, Enum):
    CONFIRMED = "confirmed"
    UNVERIFIED = "unverified"
    PENDING_REVIEW = "pending_review"


def _as_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
        try:
            parsed = datetime.fromisoformat(candidate)
        except ValueError:
            parsed = None
        if parsed is not None:
            return (
                parsed.replace(tzinfo=UTC)
                if parsed.tzinfo is None
                else parsed.astimezone(UTC)
            )
        try:
            parsed_tuple = _parse_date(text)
        except Exception:
            parsed_tuple = None
        if parsed_tuple:
            return datetime(*tuple(parsed_tuple)[:6], tzinfo=UTC)
        return None
    if isinstance(value, (time.struct_time, tuple, list)):
        parsed_tuple = _parsed_tuple(value)
        if parsed_tuple:
            try:
                return datetime(*parsed_tuple[:6], tzinfo=UTC)
            except (OverflowError, ValueError, TypeError):
                return None
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=UTC)
    return None


def format_timestamp(value: Any) -> str | None:
    moment = _as_datetime(value)
    if moment is None:
        return None
    return moment.isoformat().replace("+00:00", "Z")


def _parsed_tuple(value: Any) -> tuple | None:
    if value is None:
        return None
    if isinstance(value, time.struct_time):
        return tuple(value)
    if isinstance(value, (tuple, list)) and len(value) >= 6:
        return tuple(value)
    return None


def _parsed_json(value: Any) -> list | None:
    parsed = _parsed_tuple(value)
    return list(parsed) if parsed else None


def _parsed_from_json(value: Any) -> tuple | None:
    if isinstance(value, (tuple, list)) and len(value) >= 6:
        return tuple(value)
    return None


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _entry_value(entry: dict, key: str) -> Any:
    if key in ("updated", "updated_parsed"):
        getter = getattr(entry, "get_explicit", None)
        if getter is not None:
            return getter(key)
        return dict.get(entry, key)
    try:
        return entry.get(key)
    except AttributeError:
        return None


def _content_value(entry: dict) -> Any:
    content = _entry_value(entry, "content")
    if isinstance(content, list) and content:
        first = content[0]
        if isinstance(first, dict):
            return first.get("value")
        return first
    return None


def _identity_for(entry: dict, source: str) -> str:
    identity = _entry_value(entry, "id")
    if not identity:
        identity = _entry_value(entry, "link")
    if not identity:
        identity = "|".join(
            part or ""
            for part in (
                source,
                _entry_value(entry, "title"),
                _entry_value(entry, "published"),
            )
        )
    return str(identity)


def _entry_fingerprint(entry: dict, source: str) -> str:
    return _digest(
        {
            "source": source,
            "id": _identity_for(entry, source),
            "title": _entry_value(entry, "title"),
            "link": _entry_value(entry, "link"),
            "published": _entry_value(entry, "published"),
            "summary": _entry_value(entry, "summary"),
            "content": _content_value(entry),
        }
    )


@dataclass
class EntryUpdate:
    """The version evidence attached to one raw entry."""

    identity: str
    provenance: UpdatedProvenance
    title: str | None
    link: str | None
    published: str | None
    published_parsed: tuple | None
    updated: str | None
    updated_parsed: tuple | None
    fingerprint: str
    entry: dict = field(repr=False, default_factory=dict)

    @property
    def updated_at(self) -> datetime | None:
        return _as_datetime(self.updated_parsed) or _as_datetime(self.updated)

    @property
    def is_explicit(self) -> bool:
        return self.provenance is UpdatedProvenance.EXPLICIT


def read_entry_update(entry: dict, source: str = "") -> EntryUpdate:
    """Read an entry without letting the ``published`` fallback lie.

    ``FeedParserDict.get('updated')`` only returns values the feed actually
    declared.  The deprecated fallback remains available through item and
    attribute access for old consumers, but it is never treated as an
    explicit vendor update here.
    """

    explicit_value = _entry_value(entry, "updated")
    explicit_parsed = _entry_value(entry, "updated_parsed")
    explicit = bool(explicit_value) or bool(explicit_parsed)
    if explicit:
        provenance = UpdatedProvenance.EXPLICIT
        updated = explicit_value
        updated_parsed = _parsed_tuple(explicit_parsed)
        if not updated_parsed:
            updated_parsed = _parse_date(updated) if updated else None
            updated_parsed = _parsed_tuple(updated_parsed)
    else:
        updated = None
        updated_parsed = None
        published = _entry_value(entry, "published")
        published_parsed = _parsed_tuple(_entry_value(entry, "published_parsed"))
        if published or published_parsed:
            provenance = UpdatedProvenance.PUBLISHED_FALLBACK
        else:
            provenance = UpdatedProvenance.NONE

    published = _entry_value(entry, "published")
    published_parsed = _parsed_tuple(_entry_value(entry, "published_parsed"))
    if not published_parsed and published:
        parsed = _parse_date(published)
        published_parsed = _parsed_tuple(parsed)

    return EntryUpdate(
        identity=_identity_for(entry, source),
        provenance=provenance,
        title=_entry_value(entry, "title"),
        link=_entry_value(entry, "link"),
        published=published,
        published_parsed=published_parsed,
        updated=updated,
        updated_parsed=updated_parsed,
        fingerprint=_entry_fingerprint(entry, source),
        entry=dict(entry),
    )


@dataclass
class Evidence:
    source: str
    round_id: str
    page: int
    digest: str
    observed_at: str | None
    provenance: str
    fingerprint: str
    updated: str | None
    updated_parsed: tuple | None
    explicit_updated: str | None

    def to_dict(self) -> dict:
        return {
            "source": self.source,
            "round_id": self.round_id,
            "page": self.page,
            "digest": self.digest,
            "observed_at": self.observed_at,
            "provenance": self.provenance,
            "fingerprint": self.fingerprint,
            "updated": self.updated,
            "updated_parsed": _parsed_json(self.updated_parsed),
            "explicit_updated": self.explicit_updated,
        }

    @classmethod
    def from_dict(cls, data: dict) -> Evidence:
        return cls(
            source=str(data["source"]),
            round_id=str(data["round_id"]),
            page=int(data["page"]),
            digest=str(data["digest"]),
            observed_at=data.get("observed_at"),
            provenance=str(data["provenance"]),
            fingerprint=str(data["fingerprint"]),
            updated=data.get("updated"),
            updated_parsed=_parsed_from_json(data.get("updated_parsed")),
            explicit_updated=data.get("explicit_updated"),
        )


@dataclass
class Revision:
    number: int
    reason: str
    title: str | None
    link: str | None
    published: str | None
    published_parsed: tuple | None
    updated: str | None
    updated_parsed: tuple | None
    provenance: str
    fingerprint: str
    observed_at: str | None
    round_id: str
    page: int
    evidence_digest: str
    verified: bool
    legacy: dict = field(default_factory=dict, repr=False)

    @property
    def updated_at(self) -> datetime | None:
        return _as_datetime(self.updated_parsed) or _as_datetime(self.updated)

    @property
    def is_explicit(self) -> bool:
        return self.provenance == UpdatedProvenance.EXPLICIT.value

    def to_dict(self) -> dict:
        return {
            "number": self.number,
            "reason": self.reason,
            "title": self.title,
            "link": self.link,
            "published": self.published,
            "published_parsed": _parsed_json(self.published_parsed),
            "updated": self.updated,
            "updated_parsed": _parsed_json(self.updated_parsed),
            "provenance": self.provenance,
            "fingerprint": self.fingerprint,
            "observed_at": self.observed_at,
            "round_id": self.round_id,
            "page": self.page,
            "evidence_digest": self.evidence_digest,
            "verified": self.verified,
            "legacy": copy.deepcopy(self.legacy),
        }

    @classmethod
    def from_dict(cls, data: dict) -> Revision:
        return cls(
            number=int(data["number"]),
            reason=str(data["reason"]),
            title=data.get("title"),
            link=data.get("link"),
            published=data.get("published"),
            published_parsed=_parsed_from_json(data.get("published_parsed")),
            updated=data.get("updated"),
            updated_parsed=_parsed_from_json(data.get("updated_parsed")),
            provenance=str(data["provenance"]),
            fingerprint=str(data["fingerprint"]),
            observed_at=data.get("observed_at"),
            round_id=str(data["round_id"]),
            page=int(data["page"]),
            evidence_digest=str(data["evidence_digest"]),
            verified=bool(data["verified"]),
            legacy=copy.deepcopy(data.get("legacy") or {}),
        )


@dataclass
class ArchiveRow:
    source: str
    identity: str
    title: str | None
    link: str | None
    published: str | None
    published_parsed: tuple | None
    updated: str | None
    updated_parsed: tuple | None
    updated_provenance: str
    status: str
    first_seen: str | None
    last_seen: str | None
    revisions: list[Revision] = field(default_factory=list)
    version_evidence: list[Evidence] = field(default_factory=list)
    legacy: dict = field(default_factory=dict, repr=False)
    legacy_status: str = RowStatus.PENDING_REVIEW.value
    legacy_validated: bool = False
    pending_review: bool = True
    pending_reason: str | None = "legacy_date_unattributed"

    @property
    def current_revision(self) -> Revision:
        return self.revisions[-1]

    @property
    def revision_count(self) -> int:
        return len(self.revisions)

    def as_entry(self) -> FeedParserDict:
        """Return the legacy-compatible parsed fields for old consumers."""

        entry = FeedParserDict(
            {
                "id": self.identity,
                "guid": self.identity,
                "title": self.title,
                "link": self.link,
                "published": self.published,
                "published_parsed": self.published_parsed,
            }
        )
        if self.updated is not None:
            entry["updated"] = self.updated
            entry["updated_parsed"] = self.updated_parsed
        entry["source"] = self.source
        if self.legacy:
            entry["legacy_updated"] = self.legacy.get("updated")
            entry["legacy_updated_parsed"] = _parsed_from_json(
                self.legacy.get("updated_parsed")
            )
        return entry

    def to_dict(self) -> dict:
        return {
            "source": self.source,
            "identity": self.identity,
            "title": self.title,
            "link": self.link,
            "published": self.published,
            "published_parsed": _parsed_json(self.published_parsed),
            "updated": self.updated,
            "updated_parsed": _parsed_json(self.updated_parsed),
            "updated_provenance": self.updated_provenance,
            "status": self.status,
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
            "revisions": [revision.to_dict() for revision in self.revisions],
            "version_evidence": [
                evidence.to_dict() for evidence in self.version_evidence
            ],
            "legacy": copy.deepcopy(self.legacy),
            "legacy_status": self.legacy_status,
            "legacy_validated": self.legacy_validated,
            "pending_review": self.pending_review,
            "pending_reason": self.pending_reason,
        }

    @classmethod
    def from_dict(cls, data: dict) -> ArchiveRow:
        return cls(
            source=str(data["source"]),
            identity=str(data["identity"]),
            title=data.get("title"),
            link=data.get("link"),
            published=data.get("published"),
            published_parsed=_parsed_from_json(data.get("published_parsed")),
            updated=data.get("updated"),
            updated_parsed=_parsed_from_json(data.get("updated_parsed")),
            updated_provenance=str(data["updated_provenance"]),
            status=str(data["status"]),
            first_seen=data.get("first_seen"),
            last_seen=data.get("last_seen"),
            revisions=[
                Revision.from_dict(item) for item in data.get("revisions", [])
            ],
            version_evidence=[
                Evidence.from_dict(item)
                for item in data.get("version_evidence", [])
            ],
            legacy=copy.deepcopy(data.get("legacy") or {}),
            legacy_status=str(
                data.get("legacy_status", RowStatus.PENDING_REVIEW.value)
            ),
            legacy_validated=bool(data.get("legacy_validated", False)),
            pending_review=bool(data.get("pending_review", True)),
            pending_reason=data.get("pending_reason"),
        )


@dataclass
class ScanSegment:
    page: int
    fetched_at: str
    digest: str
    entry_ids: list[str]
    observations: list[dict] = field(default_factory=list, repr=False)
    raw_digest: str | None = None
    bozo: bool = False
    observation_count: int = 0
    verified: bool = False

    def to_dict(self) -> dict:
        return {
            "page": self.page,
            "fetched_at": self.fetched_at,
            "digest": self.digest,
            "entry_ids": list(self.entry_ids),
            "observations": copy.deepcopy(self.observations),
            "raw_digest": self.raw_digest,
            "bozo": self.bozo,
            "observation_count": self.observation_count,
            "verified": self.verified,
        }

    @classmethod
    def from_dict(cls, data: dict) -> ScanSegment:
        return cls(
            page=int(data["page"]),
            fetched_at=str(data["fetched_at"]),
            digest=str(data["digest"]),
            entry_ids=list(data.get("entry_ids") or []),
            observations=copy.deepcopy(data.get("observations") or []),
            raw_digest=data.get("raw_digest"),
            bozo=bool(data.get("bozo", False)),
            observation_count=int(data.get("observation_count", 0)),
            verified=bool(data.get("verified", False)),
        )


@dataclass
class ScanReceipt:
    round_id: str
    source: str
    kind: str
    started_at: str
    finished_at: str | None
    first_page: int
    tail_page: int
    requested_since: str | None = None
    requested_until: str | None = None
    status: str = "open"
    segments: dict[int, ScanSegment] = field(default_factory=dict)
    missing_ranges: list[list[int]] = field(default_factory=list)
    confirmed_pages: list[int] = field(default_factory=list)
    confirmed_until: str | None = None
    received_tail_page: int | None = None
    coverage_complete: bool = False
    watermark_before: str | None = None
    watermark_after: str | None = None
    watermark_reason: str | None = None

    @property
    def expected_pages(self) -> list[int]:
        return list(range(self.first_page, self.tail_page + 1))

    @property
    def received_pages(self) -> list[int]:
        return sorted(self.segments)

    @property
    def missing_pages(self) -> list[int]:
        return sorted(set(self.expected_pages) - set(self.segments))

    @property
    def unverified_pages(self) -> list[int]:
        return sorted(
            page
            for page, segment in self.segments.items()
            if not segment.verified
        )

    def refresh_coverage(self) -> None:
        received_missing = list(self.missing_pages)
        unverified = list(self.unverified_pages)
        self.missing_ranges = _compress_ranges(
            set(received_missing) | set(unverified)
        )
        confirmed: list[int] = []
        page = self.first_page
        while page in self.segments and self.segments[page].verified:
            confirmed.append(page)
            page += 1
        self.confirmed_pages = confirmed
        self.received_tail_page = max(self.segments) if self.segments else None
        self.coverage_complete = (
            bool(self.segments)
            and not received_missing
            and not unverified
        )
        if confirmed:
            self.confirmed_until = self.segments[confirmed[-1]].fetched_at
        else:
            self.confirmed_until = None

    def safe_watermark(self) -> str | None:
        """Return the coverage watermark the receipt has earned.

        Complete coverage earns the round's start time.  With a gap, the
        watermark advances only through the contiguous, confirmed page
        prefix, and never past the earliest fetch time among those pages.
        Choosing the earliest snapshot keeps the increment boundary
        conservative: entries fetched later in the round can only be seen
        again, never skipped.
        """

        if self.coverage_complete:
            return self.started_at
        if self.confirmed_pages:
            moments = [
                _as_datetime(self.segments[page].fetched_at)
                for page in self.confirmed_pages
            ]
            moments = [moment for moment in moments if moment is not None]
            if not moments:
                return None
            return format_timestamp(min(moments))
        return None

    def segment_list(self) -> list[dict]:
        return [self.segments[page].to_dict() for page in sorted(self.segments)]

    def to_dict(self) -> dict:
        self.refresh_coverage()
        return {
            "round_id": self.round_id,
            "source": self.source,
            "kind": self.kind,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "first_page": self.first_page,
            "tail_page": self.tail_page,
            "requested_since": self.requested_since,
            "requested_until": self.requested_until,
            "status": self.status,
            "segments": self.segment_list(),
            "missing_ranges": [list(item) for item in self.missing_ranges],
            "unverified_pages": list(self.unverified_pages),
            "confirmed_pages": list(self.confirmed_pages),
            "confirmed_until": self.confirmed_until,
            "received_tail_page": self.received_tail_page,
            "coverage_complete": self.coverage_complete,
            "watermark_before": self.watermark_before,
            "watermark_after": self.watermark_after,
            "watermark_reason": self.watermark_reason,
        }

    @classmethod
    def from_dict(cls, data: dict) -> ScanReceipt:
        receipt = cls(
            round_id=str(data["round_id"]),
            source=str(data["source"]),
            kind=str(data["kind"]),
            started_at=str(data["started_at"]),
            finished_at=data.get("finished_at"),
            first_page=int(data["first_page"]),
            tail_page=int(data["tail_page"]),
            requested_since=data.get("requested_since"),
            requested_until=data.get("requested_until"),
            status=str(data.get("status", "open")),
            missing_ranges=[
                [int(page) for page in item]
                for item in data.get("missing_ranges", [])
            ],
            confirmed_pages=[int(page) for page in data.get("confirmed_pages", [])],
            confirmed_until=data.get("confirmed_until"),
            received_tail_page=data.get("received_tail_page"),
            coverage_complete=bool(data.get("coverage_complete", False)),
            watermark_before=data.get("watermark_before"),
            watermark_after=data.get("watermark_after"),
            watermark_reason=data.get("watermark_reason"),
        )
        receipt.segments = {
            int(item["page"]): ScanSegment.from_dict(item)
            for item in data.get("segments", [])
        }
        return receipt


@dataclass
class Watermark:
    source: str
    as_of: str | None
    round_id: str | None
    kind: str
    confirmed: bool = True
    distorted: bool = False
    reason: str | None = None

    def to_dict(self) -> dict:
        return {
            "source": self.source,
            "as_of": self.as_of,
            "round_id": self.round_id,
            "kind": self.kind,
            "confirmed": self.confirmed,
            "distorted": self.distorted,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: dict) -> Watermark:
        return cls(
            source=str(data["source"]),
            as_of=data.get("as_of"),
            round_id=data.get("round_id"),
            kind=str(data["kind"]),
            confirmed=bool(data.get("confirmed", True)),
            distorted=bool(data.get("distorted", False)),
            reason=data.get("reason"),
        )


@dataclass
class ReadOnlyView:
    label: str
    source: str
    issued_at: str
    watermark: str | None
    digest: str
    rows: dict[str, dict] = field(repr=False, default_factory=dict)

    def row(self, identity: str) -> ArchiveRow | None:
        data = self.rows.get(identity)
        return ArchiveRow.from_dict(data) if data else None

    def to_dict(self) -> dict:
        return {
            "label": self.label,
            "source": self.source,
            "issued_at": self.issued_at,
            "watermark": self.watermark,
            "digest": self.digest,
            "rows": copy.deepcopy(self.rows),
        }

    @classmethod
    def from_dict(cls, data: dict) -> ReadOnlyView:
        return cls(
            label=str(data["label"]),
            source=str(data["source"]),
            issued_at=str(data["issued_at"]),
            watermark=data.get("watermark"),
            digest=str(data["digest"]),
            rows=copy.deepcopy(data.get("rows") or {}),
        )


def _compress_ranges(pages: Iterable[int]) -> list[list[int]]:
    result: list[list[int]] = []
    for page in sorted(set(int(item) for item in pages)):
        if result and page == result[-1][1] + 1:
            result[-1][1] = page
        else:
            result.append([page, page])
    return result


def _segment_digest(
    source: str,
    page: int,
    fetched_at: str,
    observations: list[EntryUpdate],
) -> str:
    return _digest(
        {
            "source": source,
            "page": page,
            "fetched_at": fetched_at,
            "entries": [
                {
                    "id": observation.identity,
                    "fingerprint": observation.fingerprint,
                    "provenance": observation.provenance.value,
                    "updated": observation.updated,
                }
                for observation in observations
            ],
        }
    )


def _observation_payload(observation: EntryUpdate) -> dict:
    return {
        "identity": observation.identity,
        "provenance": observation.provenance.value,
        "title": observation.title,
        "link": observation.link,
        "published": observation.published,
        "published_parsed": _parsed_json(observation.published_parsed),
        "updated": observation.updated,
        "updated_parsed": _parsed_json(observation.updated_parsed),
        "fingerprint": observation.fingerprint,
    }


def _observation_from_payload(payload: dict, source: str) -> EntryUpdate:
    return EntryUpdate(
        identity=str(payload["identity"]),
        provenance=UpdatedProvenance(str(payload["provenance"])),
        title=payload.get("title"),
        link=payload.get("link"),
        published=payload.get("published"),
        published_parsed=_parsed_from_json(payload.get("published_parsed")),
        updated=payload.get("updated"),
        updated_parsed=_parsed_from_json(payload.get("updated_parsed")),
        fingerprint=str(payload["fingerprint"]),
        entry={},
    )


class SubscriptionArchive:
    """Local, restart-safe subscription archive.

    The store is intentionally plain data so it can be serialized to JSON,
    compared in tests, or moved into an existing catalog database.
    """

    def __init__(self, source: str = "archive") -> None:
        self.source = source
        self.rows: dict[tuple[str, str], ArchiveRow] = {}
        self.receipts: dict[str, ScanReceipt] = {}
        self.watermarks: dict[str, Watermark] = {}
        self.watermark_history: list[Watermark] = []
        self.legacy_watermark: Watermark | None = None
        self.views: dict[str, ReadOnlyView] = {}
        self.raw_pages: dict[str, dict[str, str]] = {}
        self._segment_observations: dict[tuple[str, int], list[EntryUpdate]] = {}
        self._order = 0

    # ------------------------------------------------------------------
    # Row access
    # ------------------------------------------------------------------

    def row(self, identity: str, source: str | None = None) -> ArchiveRow | None:
        return self.rows.get((source or self.source, str(identity)))

    def all_rows(self, source: str | None = None) -> list[ArchiveRow]:
        source = source or self.source
        return [
            row
            for (row_source, _), row in self.rows.items()
            if row_source == source
        ]

    def pending_rows(self, source: str | None = None) -> list[ArchiveRow]:
        return [row for row in self.all_rows(source) if row.pending_review]

    def current_watermark(self, source: str | None = None) -> Watermark | None:
        return self.watermarks.get(source or self.source)

    def next_increment_start(self, source: str | None = None) -> str | None:
        watermark = self.current_watermark(source)
        return watermark.as_of if watermark and watermark.confirmed else None

    # ------------------------------------------------------------------
    # Legacy catalog migration
    # ------------------------------------------------------------------

    def import_legacy_rows(
        self,
        rows: Iterable[dict],
        legacy_watermark: Any = None,
        *,
        source: str | None = None,
    ) -> list[ArchiveRow]:
        source = source or self.source
        imported: list[ArchiveRow] = []
        for raw in rows:
            row = self._import_legacy_row(dict(raw), source)
            self.rows[(source, row.identity)] = row
            imported.append(row)

        if legacy_watermark is not None:
            self.legacy_watermark = Watermark(
                source=source,
                as_of=format_timestamp(legacy_watermark),
                round_id=None,
                kind="legacy",
                confirmed=False,
                distorted=True,
                reason="legacy updated fallback may contain published dates",
            )
            self.watermark_history.append(copy.deepcopy(self.legacy_watermark))
        return imported

    def _import_legacy_row(self, raw: dict, source: str) -> ArchiveRow:
        identity = (
            raw.get("id")
            or raw.get("guid")
            or raw.get("identity")
            or raw.get("link")
            or "|".join(
                str(raw.get(key) or "")
                for key in ("source", "title", "published")
            )
        )
        identity = str(identity)
        updated = raw.get("updated")
        updated_parsed = _parsed_tuple(raw.get("updated_parsed"))
        if not updated_parsed and updated:
            updated_parsed = _parsed_tuple(_parse_date(updated))
        published = raw.get("published")
        published_parsed = _parsed_tuple(raw.get("published_parsed"))
        if not published_parsed and published:
            published_parsed = _parsed_tuple(_parse_date(published))

        legacy = copy.deepcopy(raw)
        revision = Revision(
            number=1,
            reason="legacy",
            title=raw.get("title"),
            link=raw.get("link"),
            published=published,
            published_parsed=published_parsed,
            updated=updated,
            updated_parsed=updated_parsed,
            provenance=UpdatedProvenance.NONE.value,
            fingerprint=_entry_fingerprint(
                FeedParserDict(
                    {
                        "id": identity,
                        "title": raw.get("title"),
                        "link": raw.get("link"),
                        "published": published,
                    }
                ),
                source,
            ),
            observed_at=raw.get("last_seen"),
            round_id="legacy",
            page=-1,
            evidence_digest=_digest({"legacy": legacy}),
            verified=False,
            legacy=legacy,
        )
        return ArchiveRow(
            source=source,
            identity=identity,
            title=raw.get("title"),
            link=raw.get("link"),
            published=published,
            published_parsed=published_parsed,
            updated=updated,
            updated_parsed=updated_parsed,
            updated_provenance=UpdatedProvenance.NONE.value,
            status=RowStatus.PENDING_REVIEW.value,
            first_seen=raw.get("first_seen") or raw.get("last_seen"),
            last_seen=raw.get("last_seen"),
            revisions=[revision],
            version_evidence=[],
            legacy=legacy,
            legacy_status=RowStatus.PENDING_REVIEW.value,
            pending_review=True,
            pending_reason="legacy_date_unattributed",
        )

    def reconcile_legacy_page(
        self,
        page: int,
        raw: str | bytes,
        *,
        observed_at: Any = None,
        source: str | None = None,
    ) -> int:
        return self.reconcile_legacy_pages(
            {page: raw}, source=source, observed_at=observed_at
        )

    def reconcile_legacy_pages(
        self,
        pages: dict[Any, Any] | Iterable[tuple[Any, Any]],
        *,
        source: str | None = None,
        observed_at: Any = None,
    ) -> int:
        """Use locally stored raw pages to attribute legacy rows.

        This does not create revisions.  It only records whether a legacy
        date can be matched to an explicit ``updated`` element, or whether it
        was the deprecated ``published`` fallback.
        """

        source = source or self.source
        page_items = pages.items() if isinstance(pages, dict) else pages
        observed = format_timestamp(observed_at or time.time())
        matched = 0
        for page, raw in page_items:
            observations = self._observations_from_raw(raw, source)
            page = int(page)
            for observation in observations:
                row = self.row(observation.identity, source)
                if row is None:
                    continue
                matched += 1
                self._apply_legacy_evidence(row, observation, page, observed)
        return matched

    def _apply_legacy_evidence(
        self,
        row: ArchiveRow,
        observation: EntryUpdate,
        page: int,
        observed_at: str | None,
    ) -> None:
        legacy_revision = row.revisions[0]
        evidence = Evidence(
            source=row.source,
            round_id="legacy-reconcile",
            page=page,
            digest=observation.fingerprint,
            observed_at=observed_at,
            provenance=observation.provenance.value,
            fingerprint=observation.fingerprint,
            updated=observation.updated,
            updated_parsed=observation.updated_parsed,
            explicit_updated=(
                observation.updated
                if observation.provenance is UpdatedProvenance.EXPLICIT
                else None
            ),
        )
        row.version_evidence.append(evidence)

        if observation.provenance is not UpdatedProvenance.EXPLICIT:
            if row.status == RowStatus.PENDING_REVIEW.value:
                row.pending_reason = "published_only_no_explicit_updated"
            return

        legacy_date = _as_datetime(row.updated_parsed) or _as_datetime(row.updated)
        explicit_date = observation.updated_at
        if legacy_date and explicit_date and legacy_date == explicit_date:
            legacy_revision.verified = True
            legacy_revision.provenance = UpdatedProvenance.EXPLICIT.value
            legacy_revision.updated = observation.updated
            legacy_revision.updated_parsed = observation.updated_parsed
            row.updated = observation.updated
            row.updated_parsed = observation.updated_parsed
            row.updated_provenance = UpdatedProvenance.EXPLICIT.value
            row.status = RowStatus.CONFIRMED.value
            row.legacy_status = RowStatus.CONFIRMED.value
            row.pending_review = False
            row.pending_reason = None
            row.legacy_validated = True
        else:
            row.pending_reason = "legacy_date_differs_from_explicit_updated"

    def migrate_legacy(
        self,
        rows: Iterable[dict],
        legacy_watermark: Any,
        raw_pages: dict[Any, Any] | Iterable[tuple[Any, Any]] | None = None,
        *,
        source: str | None = None,
    ) -> list[ArchiveRow]:
        imported = self.import_legacy_rows(rows, legacy_watermark, source=source)
        if raw_pages is not None:
            self.reconcile_legacy_pages(raw_pages, source=source)
        return imported

    # ------------------------------------------------------------------
    # Rounds
    # ------------------------------------------------------------------

    def begin_round(
        self,
        round_id: str,
        *,
        kind: str | RoundKind = RoundKind.BACKFILL,
        started_at: Any = None,
        first_page: int = 0,
        tail_page: int,
        source: str | None = None,
        requested_since: Any = None,
        requested_until: Any = None,
    ) -> ScanReceipt:
        source = source or self.source
        kind_value = kind.value if isinstance(kind, RoundKind) else str(kind)
        if int(tail_page) < int(first_page):
            raise ValueError("tail_page must not precede first_page")
        if requested_since is None and kind_value == RoundKind.INCREMENTAL.value:
            requested_since = self.next_increment_start(source)
        watermark = self.current_watermark(source)
        start_moment = _as_datetime(started_at or time.time())
        receipt = ScanReceipt(
            round_id=str(round_id),
            source=source,
            kind=kind_value,
            started_at=format_timestamp(start_moment),
            finished_at=None,
            first_page=int(first_page),
            tail_page=int(tail_page),
            requested_since=format_timestamp(requested_since),
            requested_until=format_timestamp(requested_until),
            watermark_before=watermark.as_of if watermark else None,
        )
        receipt.refresh_coverage()
        self.receipts[receipt.round_id] = receipt
        return receipt

    def receipt(self, round_id: str) -> ScanReceipt:
        return self.receipts[str(round_id)]

    def reopen_round(
        self,
        round_id: str,
        *,
        tail_page: int | None = None,
    ) -> ScanReceipt:
        receipt = self.receipt(round_id)
        if receipt.status != "open":
            receipt.status = "open"
            receipt.finished_at = None
        if tail_page is not None:
            receipt.tail_page = int(tail_page)
        receipt.refresh_coverage()
        return receipt

    def ingest_raw_page(
        self,
        round_id: str,
        page: int,
        raw: str | bytes,
        *,
        fetched_at: Any = None,
        source: str | None = None,
    ) -> ScanSegment:
        source = source or self.receipt(round_id).source
        observations, bozo = self._observations_from_raw_with_bozo(raw, source)
        raw_digest = _digest(
            raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
        )
        text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
        self.raw_pages.setdefault(str(round_id), {})[str(int(page))] = text
        return self._ingest_observations(
            round_id,
            page,
            observations,
            fetched_at=fetched_at,
            raw_digest=raw_digest,
            bozo=bozo,
        )

    def ingest_segment(
        self,
        round_id: str,
        page: int,
        entries: Iterable[dict],
        *,
        fetched_at: Any = None,
        raw_digest: str | None = None,
        source: str | None = None,
    ) -> ScanSegment:
        observations = [
            read_entry_update(entry, source or self.receipt(round_id).source)
            for entry in entries
        ]
        return self._ingest_observations(
            round_id,
            page,
            observations,
            fetched_at=fetched_at,
            raw_digest=raw_digest,
        )

    def _ingest_observations(
        self,
        round_id: str,
        page: int,
        observations: list[EntryUpdate],
        *,
        fetched_at: Any,
        raw_digest: str | None,
        bozo: bool = False,
    ) -> ScanSegment:
        receipt = self.receipt(round_id)
        if receipt.status != "open":
            raise ValueError("round is already closed")
        page = int(page)
        fetched = format_timestamp(fetched_at or time.time())
        digest = _segment_digest(
            receipt.source, page, fetched, observations
        )
        segment = ScanSegment(
            page=page,
            fetched_at=fetched,
            digest=digest,
            entry_ids=[observation.identity for observation in observations],
            observations=[
                _observation_payload(observation) for observation in observations
            ],
            raw_digest=raw_digest,
            bozo=bozo,
            observation_count=len(observations),
        )
        receipt.segments[page] = segment
        self._segment_observations[(receipt.round_id, page)] = observations
        segment.verified = self.verify_segment(round_id, page)
        for observation in observations:
            self._observe(receipt, page, digest, fetched, observation)
        receipt.refresh_coverage()
        return segment

    def verify_segment(self, round_id: str, page: int) -> bool:
        """Re-verify a segment from the receipt's persisted observations.

        This must keep working after a restart, so it never depends on the
        in-memory observation cache.
        """

        receipt = self.receipt(round_id)
        segment = receipt.segments[int(page)]
        if segment.observations:
            observations = [
                _observation_from_payload(payload, receipt.source)
                for payload in segment.observations
            ]
        else:
            observations = self._segment_observations.get(
                (str(round_id), int(page))
            )
            if observations is None:
                raw = (self.raw_pages.get(str(round_id)) or {}).get(
                    str(int(page))
                )
                if raw is None:
                    return False
                observations = self._observations_from_raw(raw, receipt.source)
        digest = _segment_digest(
            receipt.source, segment.page, segment.fetched_at, observations
        )
        return digest == segment.digest

    def finish_round(self, round_id: str, *, finished_at: Any = None) -> ScanReceipt:
        receipt = self.receipt(round_id)
        if receipt.status != "open":
            return receipt
        receipt.finished_at = format_timestamp(finished_at or time.time())
        receipt.status = "closed"
        receipt.refresh_coverage()

        previous = self.current_watermark(receipt.source)
        receipt.watermark_before = previous.as_of if previous else None
        safe = receipt.safe_watermark()
        watermark: Watermark | None = None

        if receipt.coverage_complete:
            proposed = receipt.started_at
            reason = "complete_scan_coverage"
        elif safe:
            proposed = safe
            reason = "contiguous_confirmed_prefix"
        else:
            proposed = None
            reason = None

        if proposed is not None:
            current = _as_datetime(previous.as_of) if previous else None
            moment = _as_datetime(proposed)
            if (
                receipt.kind == RoundKind.BACKFILL.value
                or current is None
                or (moment is not None and moment >= current)
            ):
                watermark = Watermark(
                    source=receipt.source,
                    as_of=proposed,
                    round_id=receipt.round_id,
                    kind=receipt.kind,
                    confirmed=True,
                    distorted=False,
                    reason=reason,
                )

        if watermark is not None:
            self.watermarks[receipt.source] = watermark
            self.watermark_history.append(copy.deepcopy(watermark))
            receipt.watermark_after = watermark.as_of
            receipt.watermark_reason = watermark.reason
        else:
            receipt.watermark_after = previous.as_of if previous else None
            if proposed is None:
                receipt.watermark_reason = "gap_before_confirmed_position"
            else:
                receipt.watermark_reason = "increment_would_regress"
        return receipt

    def resume_round(
        self,
        round_id: str,
        *,
        tail_page: int | None = None,
    ) -> ScanReceipt:
        """Reopen a round so its confirmed prefix and missing range survive.

        A restart may find the round closed after only part of the pages
        arrived.  Reopening preserves every previously received segment,
        the confirmed prefix, and the still-missing ranges.
        """

        return self.reopen_round(round_id, tail_page=tail_page)

    # ------------------------------------------------------------------
    # Observations and revisions
    # ------------------------------------------------------------------

    def _observe(
        self,
        receipt: ScanReceipt,
        page: int,
        digest: str,
        fetched_at: str,
        observation: EntryUpdate,
    ) -> None:
        key = (receipt.source, observation.identity)
        row = self.rows.get(key)
        if row is None:
            row = self._create_row(receipt, page, digest, fetched_at, observation)
            self.rows[key] = row
            return

        latest = row.current_revision
        row.last_seen = fetched_at
        evidence = Evidence(
            source=receipt.source,
            round_id=receipt.round_id,
            page=page,
            digest=digest,
            observed_at=fetched_at,
            provenance=observation.provenance.value,
            fingerprint=observation.fingerprint,
            updated=observation.updated,
            updated_parsed=observation.updated_parsed,
            explicit_updated=(
                observation.updated if observation.is_explicit else None
            ),
        )
        row.version_evidence.append(evidence)

        if latest.reason == "legacy":
            self._observe_legacy_row(
                row, latest, receipt, page, digest, fetched_at, observation
            )
            return

        same_fingerprint = latest.fingerprint == observation.fingerprint
        reference = _as_datetime(latest.updated_parsed) or _as_datetime(
            latest.updated
        )
        if reference is None:
            reference = _as_datetime(latest.published_parsed) or _as_datetime(
                latest.published
            )

        if observation.is_explicit:
            if same_fingerprint:
                if latest.is_explicit:
                    if reference == observation.updated_at:
                        return
                elif reference == observation.updated_at:
                    self._confirm_revision(row, latest, observation)
                    return
            self._add_revision(
                row,
                receipt,
                page,
                digest,
                fetched_at,
                observation,
                "explicit_update",
            )
            return

        if same_fingerprint:
            return
        self._add_revision(
            row,
            receipt,
            page,
            digest,
            fetched_at,
            observation,
            "content_change",
        )

    @staticmethod
    def _confirm_revision(
        row: ArchiveRow,
        revision: Revision,
        observation: EntryUpdate,
    ) -> None:
        """Attach explicit update evidence to an existing revision."""

        revision.verified = True
        revision.provenance = UpdatedProvenance.EXPLICIT.value
        revision.updated = observation.updated
        revision.updated_parsed = observation.updated_parsed
        row.updated = observation.updated
        row.updated_parsed = observation.updated_parsed
        row.updated_provenance = UpdatedProvenance.EXPLICIT.value
        row.status = RowStatus.CONFIRMED.value

    @classmethod
    def _confirm_legacy(
        cls,
        row: ArchiveRow,
        legacy: Revision,
        observation: EntryUpdate,
    ) -> None:
        """Promote a legacy revision once explicit evidence matches it."""

        cls._confirm_revision(row, legacy, observation)
        row.legacy_status = RowStatus.CONFIRMED.value
        row.legacy_validated = True
        row.pending_review = False
        row.pending_reason = None

    def _observe_legacy_row(
        self,
        row: ArchiveRow,
        legacy: Revision,
        receipt: ScanReceipt,
        page: int,
        digest: str,
        fetched_at: str,
        observation: EntryUpdate,
    ) -> None:
        legacy_date = legacy.updated_at
        observed_date = observation.updated_at

        if observation.is_explicit:
            if legacy_date == observed_date:
                self._confirm_legacy(row, legacy, observation)
                return
            self._add_revision(
                row,
                receipt,
                page,
                digest,
                fetched_at,
                observation,
                "explicit_update",
                legacy_preserved=True,
            )
            return

        # Without a vendor-declared update, a legacy row's date cannot be
        # attributed.  Only a visible identity/content difference justifies
        # a new revision; a date-only difference leaves the legacy row
        # pending review.
        same_content = (
            legacy.title == observation.title
            and _as_datetime(legacy.published_parsed)
            == _as_datetime(observation.published_parsed)
        )
        if same_content:
            return

        self._add_revision(
            row,
            receipt,
            page,
            digest,
            fetched_at,
            observation,
            "content_change",
            legacy_preserved=True,
        )

    def _create_row(
        self,
        receipt: ScanReceipt,
        page: int,
        digest: str,
        fetched_at: str,
        observation: EntryUpdate,
    ) -> ArchiveRow:
        revision = Revision(
            number=1,
            reason="initial",
            title=observation.title,
            link=observation.link,
            published=observation.published,
            published_parsed=observation.published_parsed,
            updated=observation.updated,
            updated_parsed=observation.updated_parsed,
            provenance=observation.provenance.value,
            fingerprint=observation.fingerprint,
            observed_at=fetched_at,
            round_id=receipt.round_id,
            page=page,
            evidence_digest=digest,
            verified=observation.is_explicit,
            legacy={},
        )
        status = (
            RowStatus.CONFIRMED.value
            if observation.is_explicit
            else RowStatus.UNVERIFIED.value
        )
        return ArchiveRow(
            source=receipt.source,
            identity=observation.identity,
            title=observation.title,
            link=observation.link,
            published=observation.published,
            published_parsed=observation.published_parsed,
            updated=observation.updated,
            updated_parsed=observation.updated_parsed,
            updated_provenance=observation.provenance.value,
            status=status,
            first_seen=fetched_at,
            last_seen=fetched_at,
            revisions=[revision],
            version_evidence=[
                Evidence(
                    source=receipt.source,
                    round_id=receipt.round_id,
                    page=page,
                    digest=digest,
                    observed_at=fetched_at,
                    provenance=observation.provenance.value,
                    fingerprint=observation.fingerprint,
                    updated=observation.updated,
                    updated_parsed=observation.updated_parsed,
                    explicit_updated=(
                        observation.updated if observation.is_explicit else None
                    ),
                )
            ],
            legacy={},
            legacy_status=(
                RowStatus.CONFIRMED.value
                if observation.is_explicit
                else RowStatus.PENDING_REVIEW.value
            ),
            pending_review=not observation.is_explicit,
            pending_reason=(
                None
                if observation.is_explicit
                else "published_only_no_explicit_updated"
            ),
        )

    def _add_revision(
        self,
        row: ArchiveRow,
        receipt: ScanReceipt,
        page: int,
        digest: str,
        fetched_at: str,
        observation: EntryUpdate,
        reason: str,
        *,
        legacy_preserved: bool = False,
    ) -> Revision:
        revision = Revision(
            number=len(row.revisions) + 1,
            reason=reason,
            title=observation.title,
            link=observation.link,
            published=observation.published,
            published_parsed=observation.published_parsed,
            updated=observation.updated,
            updated_parsed=observation.updated_parsed,
            provenance=observation.provenance.value,
            fingerprint=observation.fingerprint,
            observed_at=fetched_at,
            round_id=receipt.round_id,
            page=page,
            evidence_digest=digest,
            verified=observation.is_explicit,
            legacy={},
        )
        row.revisions.append(revision)
        row.title = observation.title
        row.link = observation.link
        row.published = observation.published
        row.published_parsed = observation.published_parsed
        row.updated = observation.updated
        row.updated_parsed = observation.updated_parsed
        row.updated_provenance = observation.provenance.value
        if observation.is_explicit:
            row.status = RowStatus.CONFIRMED.value
        elif row.status != RowStatus.CONFIRMED.value:
            row.status = RowStatus.UNVERIFIED.value
        if legacy_preserved:
            row.legacy_status = (
                RowStatus.PENDING_REVIEW.value
                if row.pending_review
                else row.legacy_status
            )
            if row.pending_review:
                row.pending_reason = "legacy_date_differs_from_explicit_updated"
        return revision

    # ------------------------------------------------------------------
    # Raw feed handling
    # ------------------------------------------------------------------

    def _observations_from_raw(
        self, raw: str | bytes, source: str
    ) -> list[EntryUpdate]:
        observations, _ = self._observations_from_raw_with_bozo(raw, source)
        return observations

    @staticmethod
    def _observations_from_raw_with_bozo(
        raw: str | bytes, source: str
    ) -> tuple[list[EntryUpdate], bool]:
        from .api import parse

        if isinstance(raw, bytes):
            parsed = parse(raw)
        else:
            parsed = parse(raw)
        return (
            [read_entry_update(entry, source) for entry in parsed.entries],
            bool(parsed.get("bozo", False)),
        )

    # ------------------------------------------------------------------
    # Read-only views
    # ------------------------------------------------------------------

    def issue_view(self, label: str, *, issued_at: Any = None) -> ReadOnlyView:
        if label in self.views:
            raise ValueError(f"view {label!r} has already been issued")
        source = self.source
        rows = {
            row.identity: row.to_dict() for row in self.all_rows(source)
        }
        watermark = self.current_watermark(source)
        view = ReadOnlyView(
            label=str(label),
            source=source,
            issued_at=format_timestamp(issued_at or time.time()),
            watermark=watermark.as_of if watermark else None,
            digest=_digest(rows),
            rows=rows,
        )
        self.views[view.label] = view
        return view

    def view(self, label: str) -> ReadOnlyView:
        return self.views[str(label)]

    # ------------------------------------------------------------------
    # Serialization
    # ------------------------------------------------------------------

    def to_dict(self) -> dict:
        return {
            "source": self.source,
            "rows": [row.to_dict() for row in self.rows.values()],
            "receipts": [
                receipt.to_dict() for receipt in self.receipts.values()
            ],
            "watermarks": [
                watermark.to_dict() for watermark in self.watermarks.values()
            ],
            "watermark_history": [
                watermark.to_dict() for watermark in self.watermark_history
            ],
            "legacy_watermark": (
                self.legacy_watermark.to_dict()
                if self.legacy_watermark
                else None
            ),
            "views": [view.to_dict() for view in self.views.values()],
            "raw_pages": copy.deepcopy(self.raw_pages),
        }

    @classmethod
    def from_dict(cls, data: dict) -> SubscriptionArchive:
        archive = cls(source=str(data.get("source", "archive")))
        for item in data.get("rows", []):
            row = ArchiveRow.from_dict(item)
            archive.rows[(row.source, row.identity)] = row
        for item in data.get("receipts", []):
            receipt = ScanReceipt.from_dict(item)
            archive.receipts[receipt.round_id] = receipt
        for item in data.get("watermarks", []):
            watermark = Watermark.from_dict(item)
            archive.watermarks[watermark.source] = watermark
        archive.watermark_history = [
            Watermark.from_dict(item)
            for item in data.get("watermark_history", [])
        ]
        legacy = data.get("legacy_watermark")
        archive.legacy_watermark = (
            Watermark.from_dict(legacy) if legacy else None
        )
        for item in data.get("views", []):
            view = ReadOnlyView.from_dict(item)
            archive.views[view.label] = view
        archive.raw_pages = copy.deepcopy(data.get("raw_pages") or {})
        return archive

    def save(self, path: str) -> None:
        data = json.dumps(self.to_dict(), indent=2, sort_keys=True)
        temporary = f"{path}.tmp.{os.getpid()}"
        with open(temporary, "w", encoding="utf-8") as stream:
            stream.write(data)
        os.replace(temporary, path)

    @classmethod
    def load(cls, path: str) -> SubscriptionArchive:
        with open(path, encoding="utf-8") as stream:
            return cls.from_dict(json.load(stream))

    def report(self, round_id: str) -> dict:
        return self.receipt(round_id).to_dict()


def migrate_archive(
    catalog_rows: Iterable[dict],
    legacy_watermark: Any,
    raw_pages: dict[Any, Any] | Iterable[tuple[Any, Any]] | None = None,
    *,
    source: str = "archive",
) -> SubscriptionArchive:
    """Import an old catalog and classify it with locally stored raw pages."""

    archive = SubscriptionArchive(source=source)
    archive.migrate_legacy(
        catalog_rows,
        legacy_watermark,
        raw_pages,
        source=source,
    )
    return archive


__all__ = (
    "ArchiveRow",
    "EntryUpdate",
    "Evidence",
    "ReadOnlyView",
    "Revision",
    "RoundKind",
    "RowStatus",
    "ScanReceipt",
    "ScanSegment",
    "SubscriptionArchive",
    "UpdatedProvenance",
    "Watermark",
    "format_timestamp",
    "migrate_archive",
    "read_entry_update",
)
