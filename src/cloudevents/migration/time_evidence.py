"""
Time-evidence model for the CloudEvents v0.3 -> v1 migration ledger.

The SDK constructors (both ``cloudevents.core.v03.event.CloudEvent`` and
``cloudevents.core.v1.event.CloudEvent``) fill a missing ``time`` attribute
with ``datetime.now(utc)``.  When historical messages without an explicit
business time are decoded through them, that synthetic clock reading is
indistinguishable from real evidence and later gets booked on the decoding
date.

This module therefore treats the *raw wire time token* as the evidence of
record.  A missing token is an explicit ``pending`` fact, never a current
timestamp.  Every token keeps both its absolute instant (UTC) and the
non-zero UTC offset it was originally encoded with, so business dates can be
computed in the sender's original calendar zone instead of the processing
zone.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from dateutil.parser import isoparse

SPECVERSION_V03 = "0.3"
SPECVERSION_V1 = "1.0"

BINDING_HTTP = "http"
BINDING_KAFKA = "kafka"

MODE_BINARY = "binary"
MODE_STRUCTURED = "structured"

#: The original wire material carried an explicit ``time`` token.
STATUS_PROVEN = "proven"
#: No explicit business time was present and no valid supplement exists yet.
STATUS_PENDING = "pending"
#: A signed, verified time supplement resolved the business moment.
STATUS_SUPPLEMENTED = "supplemented"

KIND_ORIGINAL = "original"
KIND_SUPPLEMENT = "supplement"

CRASH_AFTER_NEW_ACCEPTED = "after_new_accepted"
CRASH_AFTER_OLD_SEEN = "after_old_seen"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_time_token(raw: str | None) -> "WireTime":
    """
    Parse an RFC 3339 / ISO-8601 time token while preserving its original
    offset representation.

    A ``None`` or empty token means the message carried no business time and
    yields a :class:`WireTime` with all fields empty (the pending case).
    Naive timestamps are defensively interpreted as UTC; valid CloudEvents
    time values are always timezone aware.
    """
    if raw is None:
        return WireTime(raw=None)
    text = raw.strip()
    if not text:
        return WireTime(raw=None)

    parsed = isoparse(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    offset = parsed.utcoffset()
    offset_minutes = int(offset.total_seconds() // 60) if offset else 0
    return WireTime(
        raw=text,
        instant_utc=parsed.astimezone(timezone.utc),
        offset_minutes=offset_minutes,
    )


@dataclass(frozen=True)
class WireTime:
    """The time evidence extracted from one wire message."""

    raw: str | None
    instant_utc: datetime | None = None
    offset_minutes: int | None = None

    @property
    def has_time(self) -> bool:
        return self.raw is not None and self.instant_utc is not None


def format_offset(offset_minutes: int | None) -> str:
    """Render an offset in minutes as an RFC 3339 suffix (``Z`` for zero)."""
    if offset_minutes is None:
        return ""
    if offset_minutes == 0:
        return "Z"
    sign = "+" if offset_minutes >= 0 else "-"
    minutes = abs(int(offset_minutes))
    return f"{sign}{minutes // 60:02d}:{minutes % 60:02d}"


def business_date_for(
    instant_utc: datetime | None,
    offset_minutes: int | None,
    business_timezone: str | timezone | None = None,
) -> str | None:
    """
    Return the business calendar date (``YYYY-MM-DD``) for a provable instant.

    By default the date is computed in the timezone implied by the original
    token offset (the calendar day the sender encoded).  A named business
    timezone (e.g. ``"Asia/Shanghai"``) overrides it when the migration
    defines a single booking zone.
    """
    if instant_utc is None:
        return None
    if business_timezone is not None:
        zone = (
            business_timezone
            if isinstance(business_timezone, timezone)
            else ZoneInfo(business_timezone)
        )
        return instant_utc.astimezone(zone).date().isoformat()
    if offset_minutes is None:
        return instant_utc.date().isoformat()
    zone = timezone(timedelta(minutes=int(offset_minutes)))
    return instant_utc.astimezone(zone).date().isoformat()


@dataclass
class EvidenceRevisionView:
    """One row of the append-only time-evidence timeline."""

    revision: int
    kind: str
    status: str
    raw_time: str | None
    instant_utc: datetime | None
    offset_minutes: int | None
    business_date: str | None
    binding: str | None = None
    issuer: str | None = None
    key_id: str | None = None
    verified: bool = False
    signature: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "kind": self.kind,
            "status": self.status,
            "raw_time": self.raw_time,
            "instant_utc": self.instant_utc.isoformat() if self.instant_utc else None,
            "offset_minutes": self.offset_minutes,
            "offset_suffix": format_offset(self.offset_minutes),
            "business_date": self.business_date,
            "binding": self.binding,
            "issuer": self.issuer,
            "key_id": self.key_id,
            "verified": self.verified,
        }


@dataclass
class ReplicaTimeObservation:
    """Time token seen on one actual binding replica (HTTP or Kafka)."""

    binding: str
    mode: str
    raw_time: str | None
    offset_minutes: int | None
    instant_utc: datetime | None
    fingerprint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "binding": self.binding,
            "mode": self.mode,
            "raw_time": self.raw_time,
            "offset_minutes": self.offset_minutes,
            "offset_suffix": format_offset(self.offset_minutes),
            "instant_utc": self.instant_utc.isoformat() if self.instant_utc else None,
            "fingerprint": self.fingerprint,
        }


@dataclass
class TimeFact:
    """
    Read model separating the four things the migration review must tell
    apart for one event identity:

    - ``provable_time`` / ``original_time``: the absolute instant attested by
      the original wire material (UTC);
    - ``original_offset_minutes``: the offset originally encoded with that
      time;
    - ``status`` / ``verification_status``: ``proven``, ``pending`` or
      ``supplemented`` (the verification state);
    - ``business_date``: the booking date after original evidence or a valid
      signed supplement.
    """

    event_key: str
    source: str
    event_id: str
    specversion: str
    status: str
    provable_time: datetime | None
    original_time_raw: str | None
    original_offset_minutes: int | None
    business_date: str | None
    revisions: list[EvidenceRevisionView] = field(default_factory=list)
    replicas: list[ReplicaTimeObservation] = field(default_factory=list)
    supplement: dict[str, Any] | None = None

    @property
    def pending(self) -> bool:
        return self.status == STATUS_PENDING

    @property
    def verified(self) -> bool:
        return self.status == STATUS_SUPPLEMENTED

    # Descriptive aliases matching the migration vocabulary.
    @property
    def verification_status(self) -> str:
        return self.status

    @property
    def attested_time(self) -> datetime | None:
        return self.provable_time

    @property
    def original_offset(self) -> int | None:
        return self.original_offset_minutes

    @property
    def offset_suffix(self) -> str:
        return format_offset(self.original_offset_minutes)

    def binding_offsets(self) -> dict[str, int | None]:
        """Offset per observed binding, e.g. ``{"http": 480, "kafka": 480}``."""
        result: dict[str, int | None] = {}
        for replica in self.replicas:
            result.setdefault(replica.binding, replica.offset_minutes)
        return result

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_key": self.event_key,
            "source": self.source,
            "id": self.event_id,
            "specversion": self.specversion,
            "status": self.status,
            "verification_status": self.status,
            "provable_time": self.provable_time.isoformat()
            if self.provable_time
            else None,
            "original_time": self.original_time_raw,
            "original_offset_minutes": self.original_offset_minutes,
            "original_offset_suffix": self.offset_suffix,
            "business_date": self.business_date,
            "pending": self.pending,
            "verified": self.verified,
            "binding_offsets": self.binding_offsets(),
            "replicas": [item.to_dict() for item in self.replicas],
            "revisions": [item.to_dict() for item in self.revisions],
            "supplement": self.supplement,
        }


def _parse_stored_instant(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = isoparse(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def aggregate_time_fact(
    event_row: Any,
    evidence_rows: Iterable[Any],
    observation_rows: Iterable[Any],
    business_timezone: str | timezone | None = None,
) -> TimeFact:
    """
    Aggregate persisted evidence rows into the :class:`TimeFact` read model.

    ``event_row`` is a mapping with at least ``event_key, source, event_id,
    specversion, time_status, business_date``.  Evidence and observation rows
    are sqlite ``Row``-like mappings (or plain dicts).
    """
    revisions: list[EvidenceRevisionView] = []
    original_evidence: list[EvidenceRevisionView] = []
    verified_supplements: list[EvidenceRevisionView] = []

    for row in evidence_rows:
        revision = EvidenceRevisionView(
            revision=row["revision"],
            kind=row["kind"],
            status=row["status"],
            raw_time=row["raw_time"],
            instant_utc=_parse_stored_instant(row["instant_utc"]),
            offset_minutes=row["offset_minutes"],
            business_date=row["business_date"],
            binding=row["binding"] if "binding" in row.keys() else None,
            issuer=row["issuer"],
            key_id=row["key_id"],
            verified=bool(row["verified"]),
            signature=row["signature"],
        )
        revisions.append(revision)
        if revision.kind == KIND_ORIGINAL:
            original_evidence.append(revision)
        elif revision.kind == KIND_SUPPLEMENT and revision.verified:
            verified_supplements.append(revision)

    replicas: list[ReplicaTimeObservation] = []
    for row in observation_rows:
        wire_time = parse_time_token(row["raw_time"])
        replicas.append(
            ReplicaTimeObservation(
                binding=row["binding"],
                mode=row["mode"],
                raw_time=row["raw_time"],
                offset_minutes=row["offset_minutes"],
                instant_utc=wire_time.instant_utc,
                fingerprint=row["fingerprint"],
            )
        )

    primary_original = next(
        (item for item in original_evidence if item.raw_time is not None),
        None,
    )

    supplement_view: dict[str, Any] | None = None
    if verified_supplements:
        latest = max(verified_supplements, key=lambda item: item.revision)
        status = STATUS_SUPPLEMENTED
        business_date = latest.business_date
        supplement_view = latest.to_dict()
    elif primary_original is not None:
        status = STATUS_PROVEN
        business_date = business_date_for(
            primary_original.instant_utc,
            primary_original.offset_minutes,
            business_timezone,
        )
    else:
        status = STATUS_PENDING
        business_date = None

    stored_date = (
        event_row["business_date"] if "business_date" in event_row.keys() else None
    )
    if status == STATUS_SUPPLEMENTED and stored_date:
        business_date = stored_date

    return TimeFact(
        event_key=event_row["event_key"],
        source=event_row["source"],
        event_id=event_row["event_id"],
        specversion=event_row["specversion"],
        status=status,
        provable_time=primary_original.instant_utc if primary_original else None,
        original_time_raw=primary_original.raw_time if primary_original else None,
        original_offset_minutes=primary_original.offset_minutes
        if primary_original
        else None,
        business_date=business_date,
        revisions=sorted(revisions, key=lambda item: item.revision),
        replicas=replicas,
        supplement=supplement_view,
    )
