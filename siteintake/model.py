"""Core domain records for layered channel evidence and delivered cases."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any


class Channel(str, Enum):
    HTTP = "http"
    AMQP = "amqp"


class Decision(str, Enum):
    ACCEPTED = "accepted"
    MERGED = "merged"
    CORRECTED = "corrected"
    DUPLICATE = "duplicate"
    UNAUTHORIZED = "unauthorized"
    REJECTED = "rejected"


class RejectReason(str, Enum):
    UNKNOWN_RECEIPT = "unknown_receipt"
    BAD_SIGNATURE = "bad_signature"
    WINDOW_MISMATCH = "authorization_window_does_not_cover_issuance"
    CHANNEL_NOT_AUTHORIZED = "channel_not_authorized"
    MISSING_BUSINESS_SOURCE = "missing_business_source"
    MISSING_ISSUED_AT = "missing_issued_at"
    EQUIVALENCE_NOT_CONFIRMED = "equivalence_not_confirmed"
    EQUIVALENCE_EVIDENCE_MISMATCH = "equivalence_evidence_mismatch"
    EQUIVALENCE_QTY_MISMATCH = "equivalence_quantity_mismatch"
    MALFORMED_MESSAGE = "malformed_message"


@dataclass
class WireItem:
    """A decoded/raw channel message handed to the intake worker."""

    channel: str
    dto: Any
    markers: dict[str, str]
    enqueued_perf: float
    received_at: datetime | None = None


@dataclass
class EvidenceRecord:
    """One inbound message's immutable layered evidence.

    The three site layers are deliberately kept in separate fields so a
    same-named attribute at one layer can never overwrite another:

    * ``declared_site``  - the CloudEvents ``source`` the SDK displays
    * ``payload_site``   - the ``site`` field inside the event data
    * ``transport_site`` - the channel transport marker (HTTP header /
      AMQP application property), the actual transport-level sender mark
    * ``canonical_site`` - the site adjudicated from signed issuance
      receipts for the receipt-bound business source
    """

    evidence_id: str
    channel: str
    ce_id: str
    ce_source: str | None
    declared_site: str | None
    payload_site: str | None
    transport_site: str | None
    canonical_site: str | None
    business_source: str | None
    fact_id: str | None
    metric: str | None
    qty: float | None
    issued_at: str | None
    event_time: str | None
    authz_receipt_id: str | None
    authz_valid_from: str | None
    authz_valid_until: str | None
    provenance_conflict: bool
    markers: dict[str, str]
    display_conflict: bool = False
    raw_data: dict[str, Any] = field(default_factory=dict)
    received_at: str | None = None


@dataclass
class CaseRevision:
    revision: int
    qty: float
    evidence_id: str
    receipt_id: str | None
    note: str


@dataclass
class CaseRecord:
    """A delivered business case (one fact, or a formally merged equivalence group)."""

    case_key: str
    fact_id: str
    case_site: str
    business_source: str
    qty: float
    metric: str | None
    primary_evidence_id: str
    evidence_ids: list[str] = field(default_factory=list)
    channels: list[str] = field(default_factory=list)
    merge_receipt_id: str | None = None
    association_receipt_ids: list[str] = field(default_factory=list)
    revisions: list[CaseRevision] = field(default_factory=list)
    created_at: str | None = None
    updated_at: str | None = None

    def current_revision(self) -> CaseRevision | None:
        return self.revisions[-1] if self.revisions else None


@dataclass
class QuarantineEntry:
    evidence_id: str
    channel: str
    ce_id: str | None
    reason: str
    detail: str
    received_at: str
    raw_summary: dict[str, Any] = field(default_factory=dict)


@dataclass
class ProcessOutcome:
    decision: Decision
    evidence_id: str
    case_key: str | None = None
    reason: str | None = None
    detail: str | None = None
    latency_ms: float | None = None
