"""Evidence-backed daily reporting for repeatedly labelled scrape sites.

The model keeps four kinds of input separate:

* start/stop scrape tickets describe when collection was requested;
* report receipts describe a valid report received from the device;
* process generations describe which exporter process produced a sample;
* exporter samples are raw observations, not by themselves a valid report.

Keeping these inputs separate is what lets a report distinguish a station that
has not started yet, a measured zero, a stale zero left behind after collection
stopped, and a missing zero that was never reported by the device.

Reports are issued against a knowledge cutoff.  Evidence received after that
cutoff is invisible to the version, and can only change a later supplement.
Each version also records which ``(site, label, interval)`` records were
recomputed, so a late ticket for one site does not invalidate unrelated sites.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from types import MappingProxyType
from typing import Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple, Union


TimeLike = Union[datetime, str, int, float]


def _utc(value: TimeLike) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, str):
        return _utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, timezone.utc)
    raise TypeError("expected a datetime, ISO 8601 string, or Unix timestamp")


def _utc_optional(value: Optional[TimeLike]) -> Optional[datetime]:
    if value is None:
        return None
    return _utc(value)


def _iso(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True, order=True)
class Interval:
    """A half-open report interval ``[start, end)``."""

    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        start = _utc(self.start)
        end = _utc(self.end)
        if end <= start:
            raise ValueError("interval end must be after interval start")
        object.__setattr__(self, "start", start)
        object.__setattr__(self, "end", end)

    def contains(self, value: TimeLike) -> bool:
        moment = _utc(value)
        return self.start <= moment < self.end

    def overlaps(self, other: "Interval") -> bool:
        return self.start < other.end and other.start < self.end

    def intersection(self, other: "Interval") -> Optional["Interval"]:
        start = max(self.start, other.start)
        end = min(self.end, other.end)
        if end <= start:
            return None
        return Interval(start, end)

    @property
    def duration(self) -> timedelta:
        return self.end - self.start

    def __str__(self) -> str:
        return f"{_iso(self.start)}/{_iso(self.end)}"


class EvidenceKind(str, Enum):
    TICKET = "ticket"
    RECEIPT = "receipt"
    GENERATION = "generation"
    SAMPLE = "sample"


class TicketAction(str, Enum):
    START = "start"
    STOP = "stop"


class ReportState(str, Enum):
    """How a station record should be read in a daily report."""

    NOT_STARTED = "not_started"
    TRUE_ZERO = "true_zero"
    MEASURED = "measured"
    STALE = "stale"
    MISSING = "missing"
    PENDING_REVIEW = "pending_review"


class VersionKind(str, Enum):
    ISSUED = "issued"
    SUPPLEMENT = "supplement"


class Evidence:
    """Common interface implemented by all ledger evidence."""

    @property
    def evidence_id(self) -> str:
        raise NotImplementedError

    @property
    def kind(self) -> EvidenceKind:
        raise NotImplementedError

    @property
    def knowledge_time(self) -> datetime:
        raise NotImplementedError


@dataclass(frozen=True)
class ScrapeTicket(Evidence):
    """A request to start or stop collection for a site."""

    ticket_id: str
    site_id: str
    action: TicketAction
    effective_at: datetime
    received_at: datetime
    source: str
    label: Optional[str] = None
    generation: Optional[str] = None
    note: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "action", TicketAction(self.action))
        object.__setattr__(self, "effective_at", _utc(self.effective_at))
        object.__setattr__(self, "received_at", _utc(self.received_at))

    @property
    def evidence_id(self) -> str:
        return self.ticket_id

    @property
    def kind(self) -> EvidenceKind:
        return EvidenceKind.TICKET

    @property
    def knowledge_time(self) -> datetime:
        return self.received_at


@dataclass(frozen=True)
class ReportReceipt(Evidence):
    """A report signed for by the receiving system.

    ``valid_from`` and ``valid_to`` describe the window the report covers,
    which may predate ``received_at``.  A late receipt can therefore widen the
    effective coverage of an earlier interval in a supplement.
    """

    receipt_id: str
    site_id: str
    valid_from: datetime
    valid_to: datetime
    received_at: datetime
    value: float
    source: str
    valid: bool = True
    label: Optional[str] = None
    generation: Optional[str] = None
    device_id: Optional[str] = None

    def __post_init__(self) -> None:
        start = _utc(self.valid_from)
        end = _utc(self.valid_to)
        if end <= start:
            raise ValueError("receipt valid_to must be after valid_from")
        object.__setattr__(self, "valid_from", start)
        object.__setattr__(self, "valid_to", end)
        object.__setattr__(self, "received_at", _utc(self.received_at))

    @property
    def evidence_id(self) -> str:
        return self.receipt_id

    @property
    def kind(self) -> EvidenceKind:
        return EvidenceKind.RECEIPT

    @property
    def knowledge_time(self) -> datetime:
        return self.received_at

    @property
    def coverage(self) -> Interval:
        return Interval(self.valid_from, self.valid_to)


@dataclass(frozen=True)
class ProcessGeneration(Evidence):
    """The lifetime of one exporter process generation."""

    generation_id: str
    site_id: str
    generation: str
    started_at: datetime
    source: str
    ended_at: Optional[datetime] = None
    received_at: Optional[datetime] = None
    pid: Optional[int] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "started_at", _utc(self.started_at))
        object.__setattr__(self, "ended_at", _utc_optional(self.ended_at))
        object.__setattr__(self, "received_at", _utc_optional(self.received_at))
        if self.ended_at is not None and self.ended_at <= self.started_at:
            raise ValueError("generation ended_at must be after started_at")

    @property
    def evidence_id(self) -> str:
        return self.generation_id

    @property
    def kind(self) -> EvidenceKind:
        return EvidenceKind.GENERATION

    @property
    def knowledge_time(self) -> datetime:
        return self.received_at or self.started_at

    def covers(self, value: TimeLike) -> bool:
        moment = _utc(value)
        return self.started_at <= moment and (
            self.ended_at is None or moment < self.ended_at
        )


@dataclass(frozen=True)
class ExporterSample(Evidence):
    """A raw value exposed by an exporter at a point in time."""

    sample_id: str
    site_id: str
    label: str
    value: float
    timestamp: datetime
    source: str
    received_at: Optional[datetime] = None
    generation: Optional[str] = None
    exporter_id: Optional[str] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "timestamp", _utc(self.timestamp))
        object.__setattr__(self, "received_at", _utc_optional(self.received_at))

    @property
    def evidence_id(self) -> str:
        return self.sample_id

    @property
    def kind(self) -> EvidenceKind:
        return EvidenceKind.SAMPLE

    @property
    def knowledge_time(self) -> datetime:
        return self.received_at or self.timestamp


@dataclass(frozen=True)
class Ingestion:
    """A ledger entry and its monotonically increasing sequence number."""

    sequence: int
    evidence: Evidence

    @property
    def site_id(self) -> str:
        return self.evidence.site_id


@dataclass(frozen=True)
class SourceClaim:
    """One source's start/stop interpretation for an interval."""

    source: str
    claim: str
    ticket_ids: Tuple[str, ...]
    effective_at: Optional[datetime]

    def to_dict(self) -> Dict[str, object]:
        return {
            "source": self.source,
            "claim": self.claim,
            "ticket_ids": list(self.ticket_ids),
            "effective_at": _iso(self.effective_at),
        }


@dataclass(frozen=True)
class EvidenceConflict:
    """A conflict that must stay visible until a human resolves it."""

    site_id: str
    interval: Interval
    reason: str
    claims: Tuple[SourceClaim, ...]
    evidence_ids: Tuple[str, ...]

    def to_dict(self) -> Dict[str, object]:
        return {
            "site_id": self.site_id,
            "interval_start": _iso(self.interval.start),
            "interval_end": _iso(self.interval.end),
            "reason": self.reason,
            "claims": [claim.to_dict() for claim in self.claims],
            "evidence_ids": list(self.evidence_ids),
        }


@dataclass(frozen=True, order=True)
class RecordKey:
    site_id: str
    label: str
    interval: Interval


@dataclass(frozen=True)
class StationEntry:
    """The reportable result for one site, label and interval."""

    site_id: str
    label: str
    interval: Interval
    state: ReportState
    value: Optional[float]
    observed_value: Optional[float]
    coverage: Optional[Interval]
    gaps: Tuple[Interval, ...] = ()
    adopted_evidence: Tuple[str, ...] = ()
    tickets: Tuple[str, ...] = ()
    receipts: Tuple[str, ...] = ()
    samples: Tuple[str, ...] = ()
    generations: Tuple[str, ...] = ()
    conflicts: Tuple[EvidenceConflict, ...] = ()
    reason: str = ""

    @property
    def key(self) -> RecordKey:
        return RecordKey(self.site_id, self.label, self.interval)

    @property
    def review_required(self) -> bool:
        return self.state is ReportState.PENDING_REVIEW

    @property
    def coverage_start(self) -> Optional[datetime]:
        return None if self.coverage is None else self.coverage.start

    @property
    def coverage_end(self) -> Optional[datetime]:
        return None if self.coverage is None else self.coverage.end

    def to_dict(self) -> Dict[str, object]:
        return {
            "site_id": self.site_id,
            "label": self.label,
            "interval_start": _iso(self.interval.start),
            "interval_end": _iso(self.interval.end),
            "state": self.state.value,
            "value": self.value,
            "observed_value": self.observed_value,
            "coverage_start": _iso(self.coverage_start),
            "coverage_end": _iso(self.coverage_end),
            "gaps": [
                {"start": _iso(gap.start), "end": _iso(gap.end)}
                for gap in self.gaps
            ],
            "adopted_evidence": list(self.adopted_evidence),
            "tickets": list(self.tickets),
            "receipts": list(self.receipts),
            "samples": list(self.samples),
            "generations": list(self.generations),
            "conflicts": [conflict.to_dict() for conflict in self.conflicts],
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ReportPolicy:
    """Tunable reporting semantics."""

    interval: timedelta = timedelta(hours=1)
    default_label: str = ""
    require_start_ticket: bool = False
    reuse_unchanged_entries: bool = True

    def __post_init__(self) -> None:
        if self.interval <= timedelta(0):
            raise ValueError("report interval must be positive")

    def intervals(self, report_start: TimeLike, report_end: TimeLike) -> Tuple[Interval, ...]:
        start = _utc(report_start)
        end = _utc(report_end)
        if end <= start:
            raise ValueError("report end must be after report start")
        result: List[Interval] = []
        cursor = start
        while cursor < end:
            next_cursor = min(cursor + self.interval, end)
            result.append(Interval(cursor, next_cursor))
            cursor = next_cursor
        return tuple(result)


@dataclass(frozen=True)
class TimelinePoint:
    version_id: str
    cutoff: datetime
    entry: StationEntry

    def to_dict(self) -> Dict[str, object]:
        return {
            "version_id": self.version_id,
            "cutoff": _iso(self.cutoff),
            "entry": self.entry.to_dict(),
        }


@dataclass(frozen=True)
class ReportVersion:
    """An immutable report issued against one evidence cutoff."""

    report_id: str
    kind: VersionKind
    cutoff: datetime
    report_start: datetime
    report_end: datetime
    interval: timedelta
    parent_id: Optional[str]
    through_sequence: int
    entries: Mapping[RecordKey, StationEntry]
    recomputed_keys: Tuple[RecordKey, ...] = ()
    late_evidence: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", VersionKind(self.kind))
        object.__setattr__(self, "cutoff", _utc(self.cutoff))
        object.__setattr__(self, "report_start", _utc(self.report_start))
        object.__setattr__(self, "report_end", _utc(self.report_end))
        object.__setattr__(self, "entries", MappingProxyType(dict(self.entries)))

    @property
    def window(self) -> Interval:
        return Interval(self.report_start, self.report_end)

    def entry(self, site_id: str, label: str, interval: Interval) -> Optional[StationEntry]:
        return self.entries.get(RecordKey(site_id, label, interval))

    def entries_for(self, site_id: str, label: Optional[str] = None) -> Tuple[StationEntry, ...]:
        return tuple(
            entry for key, entry in self.entries.items()
            if key.site_id == site_id and (label is None or key.label == label)
        )

    def station(self, site_id: str, label: Optional[str] = None) -> Tuple[StationEntry, ...]:
        """Alias for :meth:`entries_for`, including reused entries."""
        return self.entries_for(site_id, label)

    def values(self) -> Tuple[StationEntry, ...]:
        return tuple(entry for _, entry in sorted(self.entries.items()))

    def to_dict(self) -> Dict[str, object]:
        return {
            "report_id": self.report_id,
            "kind": self.kind.value,
            "cutoff": _iso(self.cutoff),
            "report_start": _iso(self.report_start),
            "report_end": _iso(self.report_end),
            "interval_seconds": self.interval.total_seconds(),
            "parent_id": self.parent_id,
            "through_sequence": self.through_sequence,
            "recomputed_keys": [
                {
                    "site_id": key.site_id,
                    "label": key.label,
                    "interval_start": _iso(key.interval.start),
                    "interval_end": _iso(key.interval.end),
                }
                for key in self.recomputed_keys
            ],
            "late_evidence": list(self.late_evidence),
            "entries": [entry.to_dict() for _, entry in sorted(self.entries.items())],
        }


class EvidenceLedger:
    """Append-only ingestion of tickets, receipts, generations and samples."""

    def __init__(self) -> None:
        self._sequence = 0
        self._entries: List[Ingestion] = []
        self._by_id: Dict[str, Ingestion] = {}

    @property
    def sequence(self) -> int:
        return self._sequence

    def add(self, evidence: Evidence) -> Ingestion:
        if not isinstance(evidence, (ScrapeTicket, ReportReceipt, ProcessGeneration, ExporterSample)):
            raise TypeError("unsupported evidence type")
        identity = evidence.evidence_id
        if not identity:
            raise ValueError("evidence_id must not be empty")
        if identity in self._by_id:
            raise ValueError(f"duplicate evidence id: {identity}")
        self._sequence += 1
        ingestion = Ingestion(self._sequence, evidence)
        self._entries.append(ingestion)
        self._by_id[identity] = ingestion
        return ingestion

    def add_many(self, evidence: Iterable[Evidence]) -> Tuple[Ingestion, ...]:
        return tuple(self.add(item) for item in evidence)

    def add_dicts(self, items: Iterable[Mapping[str, object]]) -> Tuple[Ingestion, ...]:
        """Add evidence from JSON-style payloads selected by ``kind``."""
        built: List[Evidence] = []
        for item in items:
            kind = item.get("kind")
            payload = {key: value for key, value in item.items() if key != "kind"}
            if kind == EvidenceKind.TICKET.value:
                built.append(ScrapeTicket(**payload))  # type: ignore[arg-type]
            elif kind == EvidenceKind.RECEIPT.value:
                built.append(ReportReceipt(**payload))  # type: ignore[arg-type]
            elif kind == EvidenceKind.GENERATION.value:
                built.append(ProcessGeneration(**payload))  # type: ignore[arg-type]
            elif kind == EvidenceKind.SAMPLE.value:
                built.append(ExporterSample(**payload))  # type: ignore[arg-type]
            else:
                raise ValueError(f"unknown evidence kind: {kind!r}")
        return self.add_many(built)

    def get(self, evidence_id: str) -> Optional[Evidence]:
        ingestion = self._by_id.get(evidence_id)
        if ingestion is None:
            return None
        return ingestion.evidence

    def ingestion(self, evidence_id: str) -> Optional[Ingestion]:
        return self._by_id.get(evidence_id)

    def entries(self) -> Tuple[Ingestion, ...]:
        return tuple(self._entries)

    def entries_through(self, sequence: int) -> Tuple[Ingestion, ...]:
        return tuple(item for item in self._entries if item.sequence <= sequence)

    def __len__(self) -> int:
        return len(self._entries)

    def __iter__(self) -> Iterator[Ingestion]:
        return iter(self._entries)

    def to_dict(self) -> Dict[str, object]:
        return {
            "sequence": self._sequence,
            "evidence": [
                {
                    "sequence": item.sequence,
                    "evidence_id": item.evidence.evidence_id,
                    "kind": item.evidence.kind.value,
                    "site_id": item.evidence.site_id,
                    "knowledge_time": _iso(item.evidence.knowledge_time),
                }
                for item in self._entries
            ],
        }


def _source_claim(tickets: Sequence[ScrapeTicket], interval: Interval) -> SourceClaim:
    """Summarize one source's start/stop view without reading other sources."""
    ordered = sorted(tickets, key=lambda t: (t.effective_at, t.ticket_id))
    claim = "unknown"
    chosen: Optional[ScrapeTicket] = None
    for ticket in ordered:
        if ticket.effective_at > interval.start:
            break
        claim = "active" if ticket.action is TicketAction.START else "stopped"
        chosen = ticket
    return SourceClaim(
        source=tickets[0].source,
        claim=claim,
        ticket_ids=tuple(t.ticket_id for t in tickets),
        effective_at=None if chosen is None else chosen.effective_at,
    )


def _ticket_state(
    tickets: Sequence[ScrapeTicket],
    interval: Interval,
) -> Tuple[str, Optional[datetime], Tuple[EvidenceConflict, ...]]:
    if not tickets:
        return "unknown", None, ()

    by_source: Dict[str, List[ScrapeTicket]] = {}
    for ticket in tickets:
        by_source.setdefault(ticket.source, []).append(ticket)
    claims = tuple(
        _source_claim(source_tickets, interval)
        for source_tickets in by_source.values()
    )
    claim_values = {claim.claim for claim in claims if claim.claim != "unknown"}
    if len(claim_values) > 1:
        conflict = EvidenceConflict(
            site_id=tickets[0].site_id,
            interval=interval,
            reason="start/stop ticket sources disagree",
            claims=claims,
            evidence_ids=tuple(t.ticket_id for t in tickets),
        )
        return ReportState.PENDING_REVIEW.value, None, (conflict,)

    relevant = [claim for claim in claims if claim.claim != "unknown"]
    if not relevant:
        return "unknown", None, ()

    ordered = sorted(tickets, key=lambda t: (t.effective_at, t.ticket_id))
    state = "unknown"
    effective: Optional[datetime] = None
    for ticket in ordered:
        if ticket.effective_at > interval.start:
            break
        state = "active" if ticket.action is TicketAction.START else "stopped"
        effective = ticket.effective_at
    return state, effective, ()


def _coverage_gaps(interval: Interval, coverage: Interval) -> Tuple[Interval, ...]:
    gaps: List[Interval] = []
    if interval.start < coverage.start:
        gap = interval.intersection(Interval(interval.start, coverage.start))
        if gap:
            gaps.append(gap)
    if coverage.end < interval.end:
        gap = interval.intersection(Interval(coverage.end, interval.end))
        if gap:
            gaps.append(gap)
    return tuple(gaps)


def _touches(evidence: Evidence, report_start: datetime, report_end: datetime) -> bool:
    if isinstance(evidence, ReportReceipt):
        return evidence.coverage.overlaps(Interval(report_start, report_end))
    if isinstance(evidence, ExporterSample):
        return report_start <= evidence.timestamp < report_end
    if isinstance(evidence, ScrapeTicket):
        return evidence.effective_at < report_end
    if isinstance(evidence, ProcessGeneration):
        generation_end = evidence.ended_at or report_end
        return evidence.started_at < report_end and generation_end > report_start
    return False


def _make_entry(
    site_id: str,
    label: str,
    interval: Interval,
    state: ReportState,
    tickets: Sequence[ScrapeTicket],
    receipts: Sequence[ReportReceipt],
    generations: Sequence[ProcessGeneration],
    samples: Sequence[ExporterSample],
    *,
    value: Optional[float] = None,
    observed_value: Optional[float] = None,
    coverage: Optional[Interval] = None,
    adopted: Sequence[Evidence] = (),
    conflicts: Sequence[EvidenceConflict] = (),
    reason: str = "",
) -> StationEntry:
    gaps = () if coverage is None else _coverage_gaps(interval, coverage)
    return StationEntry(
        site_id=site_id,
        label=label,
        interval=interval,
        state=state,
        value=value,
        observed_value=observed_value,
        coverage=coverage,
        gaps=gaps,
        adopted_evidence=tuple(sorted(item.evidence_id for item in adopted)),
        tickets=tuple(sorted(t.ticket_id for t in tickets)),
        receipts=tuple(sorted(r.receipt_id for r in receipts)),
        samples=tuple(sorted(s.sample_id for s in samples)),
        generations=tuple(sorted(g.generation_id for g in generations)),
        conflicts=tuple(conflicts),
        reason=reason,
    )


def _resolve_entry(
    site_id: str,
    label: str,
    interval: Interval,
    tickets: Sequence[ScrapeTicket],
    receipts: Sequence[ReportReceipt],
    generations: Sequence[ProcessGeneration],
    samples: Sequence[ExporterSample],
    policy: ReportPolicy,
) -> StationEntry:
    """Resolve one site/label/interval without consulting other sites."""

    ticket_state, ticket_effective, ticket_conflicts = _ticket_state(tickets, interval)
    if ticket_state == ReportState.PENDING_REVIEW.value:
        return _make_entry(
            site_id, label, interval, ReportState.PENDING_REVIEW,
            tickets, receipts, generations, samples,
            adopted=tuple(tickets),
            conflicts=ticket_conflicts,
            reason="start/stop sources conflict; awaiting review",
        )

    if not tickets and policy.require_start_ticket:
        return _make_entry(
            site_id, label, interval, ReportState.NOT_STARTED,
            tickets, receipts, generations, samples,
            reason="no start ticket",
        )

    if ticket_state == "stopped":
        stopped_at = ticket_effective
        if stopped_at is not None and stopped_at <= interval.start:
            interval_samples = [
                sample for sample in samples if interval.contains(sample.timestamp)
            ]
            latest = (
                max(interval_samples, key=lambda s: (s.timestamp, s.sample_id))
                if interval_samples else None
            )
            return _make_entry(
                site_id, label, interval, ReportState.STALE,
                tickets, receipts, generations, samples,
                observed_value=None if latest is None else latest.value,
                adopted=() if latest is None else (latest,),
                reason="collection stopped before interval; exporter value is stale",
            )

    valid_receipts = [
        receipt for receipt in receipts
        if receipt.valid and receipt.coverage.overlaps(interval)
    ]
    if valid_receipts:
        adopted = max(valid_receipts, key=lambda r: (r.received_at, r.receipt_id))
        overlap = interval.intersection(adopted.coverage)
        assert overlap is not None
        value = adopted.value
        state = ReportState.TRUE_ZERO if value == 0 else ReportState.MEASURED
        gaps = _coverage_gaps(interval, adopted.coverage)
        reason = "valid report received"
        if gaps:
            reason = "valid report covers only part of interval"
        return _make_entry(
            site_id, label, interval, state,
            tickets, receipts, generations, samples,
            value=value, observed_value=value, coverage=overlap,
            adopted=(adopted,),
            reason=reason,
        )

    interval_samples = [
        sample for sample in samples if interval.contains(sample.timestamp)
    ]
    if interval_samples:
        latest = max(interval_samples, key=lambda s: (s.timestamp, s.sample_id))
        generation_ok = latest.generation is None
        if latest.generation is not None:
            matching = [g for g in generations if g.generation == latest.generation]
            generation_ok = any(g.covers(latest.timestamp) for g in matching)
        if latest.generation is not None and not generation_ok:
            state = ReportState.STALE
            reason = "exporter sample comes from an inactive process generation"
        elif ticket_state == "stopped":
            state = ReportState.STALE
            reason = "exporter sample left behind after collection stopped"
        else:
            state = ReportState.MISSING
            reason = "exporter sample without a signed device report"
        return _make_entry(
            site_id, label, interval, state,
            tickets, receipts, generations, samples,
            observed_value=latest.value,
            adopted=(latest,),
            reason=reason,
        )

    future_start = any(
        ticket.action is TicketAction.START and ticket.effective_at > interval.start
        for ticket in tickets
    )
    if ticket_state == "unknown" and future_start:
        return _make_entry(
            site_id, label, interval, ReportState.NOT_STARTED,
            tickets, receipts, generations, samples,
            reason="start ticket takes effect after interval",
        )

    if ticket_state == "active" and ticket_effective is not None and ticket_effective >= interval.end:
        return _make_entry(
            site_id, label, interval, ReportState.NOT_STARTED,
            tickets, receipts, generations, samples,
            reason="start ticket takes effect after interval",
        )

    return _make_entry(
        site_id, label, interval, ReportState.MISSING,
        tickets, receipts, generations, samples,
        reason="no valid report for interval",
    )


def _resolved_label(label: Optional[str], default_label: str) -> str:
    return default_label if label is None else label


def _labels_for(
    tickets: Sequence[ScrapeTicket],
    receipts: Sequence[ReportReceipt],
    samples: Sequence[ExporterSample],
    default_label: str,
) -> Tuple[str, ...]:
    labels = {_resolved_label(t.label, default_label) for t in tickets}
    labels.update(_resolved_label(r.label, default_label) for r in receipts)
    labels.update(_resolved_label(s.label, default_label) for s in samples)
    return tuple(sorted(labels))


def _affected_intervals(
    evidence: Evidence,
    policy: ReportPolicy,
    report_start: datetime,
    report_end: datetime,
) -> Tuple[Interval, ...]:
    intervals = policy.intervals(report_start, report_end)
    if isinstance(evidence, ReportReceipt):
        return tuple(i for i in intervals if i.overlaps(evidence.coverage))
    if isinstance(evidence, ExporterSample):
        return tuple(i for i in intervals if i.contains(evidence.timestamp))
    if isinstance(evidence, ScrapeTicket):
        return tuple(i for i in intervals if evidence.effective_at < i.end)
    if isinstance(evidence, ProcessGeneration):
        end = evidence.ended_at or report_end
        return tuple(i for i in intervals if max(evidence.started_at, i.start) < min(end, i.end))
    return intervals


class DailyReporter:
    """Issue and supplement evidence-backed daily reports."""

    def __init__(self, ledger: Optional[EvidenceLedger] = None,
                 policy: Optional[ReportPolicy] = None) -> None:
        self.ledger = ledger if ledger is not None else EvidenceLedger()
        self.policy = policy if policy is not None else ReportPolicy()
        self._versions: Dict[str, ReportVersion] = {}
        self._order: List[str] = []

    @property
    def versions(self) -> Tuple[ReportVersion, ...]:
        return tuple(self._versions[report_id] for report_id in self._order)

    def version(self, report_id: str) -> ReportVersion:
        try:
            return self._versions[report_id]
        except KeyError:
            raise KeyError(f"unknown report version: {report_id}") from None

    def history(
        self,
        site_id: str,
        label: Optional[str] = None,
        interval: Optional[Interval] = None,
    ) -> Tuple[TimelinePoint, ...]:
        """Return every version's view for one station record."""
        points: List[TimelinePoint] = []
        for report_id in self._order:
            version = self._versions[report_id]
            if interval is None:
                entries = version.entries_for(site_id, label)
            else:
                entries = tuple(
                    entry for entry in version.entries_for(site_id, label)
                    if entry.interval == interval
                )
            for entry in entries:
                points.append(TimelinePoint(report_id, version.cutoff, entry))
        return tuple(points)

    def daily_chart(
        self,
        site_id: str,
        label: Optional[str] = None,
    ) -> Tuple[Tuple[RecordKey, Tuple[TimelinePoint, ...]], ...]:
        """Group a station's history by interval for a daily-state chart."""
        records: Dict[RecordKey, List[TimelinePoint]] = {}
        for report_id in self._order:
            version = self._versions[report_id]
            for entry in version.entries_for(site_id, label):
                records.setdefault(entry.key, []).append(
                    TimelinePoint(report_id, version.cutoff, entry)
                )
        return tuple(
            (key, tuple(points)) for key, points in sorted(records.items())
        )

    def reconciliation(self, report_id: str) -> Dict[str, object]:
        """Audit payload tying coverage, emitted values and adopted evidence."""
        version = self.version(report_id)
        adopted = sorted({
            evidence_id
            for entry in version.entries.values()
            for evidence_id in entry.adopted_evidence
        })
        pending = sorted({
            evidence_id
            for entry in version.entries.values()
            for conflict in entry.conflicts
            for evidence_id in conflict.evidence_ids
        })
        return {
            "report_id": version.report_id,
            "kind": version.kind.value,
            "parent_id": version.parent_id,
            "cutoff": _iso(version.cutoff),
            "coverage": {
                "report_start": _iso(version.report_start),
                "report_end": _iso(version.report_end),
            },
            "through_sequence": version.through_sequence,
            "late_evidence": list(version.late_evidence),
            "adopted_evidence": adopted,
            "pending_evidence": pending,
            "recomputed_records": len(version.recomputed_keys),
            "emitted": [
                {
                    "site_id": entry.site_id,
                    "label": entry.label,
                    "interval_start": _iso(entry.interval.start),
                    "interval_end": _iso(entry.interval.end),
                    "value": entry.value,
                    "observed_value": entry.observed_value,
                    "state": entry.state.value,
                    "tickets": list(entry.tickets),
                    "receipts": list(entry.receipts),
                    "samples": list(entry.samples),
                    "generations": list(entry.generations),
                    "adopted_evidence": list(entry.adopted_evidence),
                }
                for _, entry in sorted(version.entries.items())
            ],
        }

    def export(self) -> Dict[str, object]:
        """Serialize the ledger and every issued version for later reopening."""
        return {
            "ledger": self.ledger.to_dict(),
            "versions": [version.to_dict() for version in self.versions],
        }

    def issue(
        self,
        report_id: str,
        cutoff: TimeLike,
        report_start: TimeLike,
        report_end: TimeLike,
    ) -> ReportVersion:
        """Issue a version that only sees evidence known by ``cutoff``."""
        if report_id in self._versions:
            raise ValueError(f"report version already exists: {report_id}")
        cutoff_time = _utc(cutoff)
        start = _utc(report_start)
        end = _utc(report_end)
        if end <= start:
            raise ValueError("report end must be after report start")
        through_sequence = self._sequence_at(cutoff_time)
        entries = self._compute(start, end, cutoff_time, through_sequence)
        version = ReportVersion(
            report_id=report_id,
            kind=VersionKind.ISSUED,
            cutoff=cutoff_time,
            report_start=start,
            report_end=end,
            interval=self.policy.interval,
            parent_id=None,
            through_sequence=through_sequence,
            entries=entries,
            recomputed_keys=tuple(sorted(entries)),
        )
        self._versions[report_id] = version
        self._order.append(report_id)
        return version

    def _sequence_at(self, cutoff: datetime) -> int:
        """Highest ledger sequence whose evidence is known by ``cutoff``."""
        return max(
            (item.sequence for item in self.ledger
             if item.evidence.knowledge_time <= cutoff),
            default=0,
        )

    def supplement(
        self,
        report_id: str,
        parent_id: str,
        cutoff: TimeLike,
    ) -> ReportVersion:
        """Issue a version that revisits only records touched by late evidence."""
        if report_id in self._versions:
            raise ValueError(f"report version already exists: {report_id}")
        parent = self.version(parent_id)
        cutoff_time = _utc(cutoff)
        if cutoff_time < parent.cutoff:
            raise ValueError("supplement cutoff cannot precede its parent cutoff")

        through_sequence = max(
            parent.through_sequence,
            self._sequence_at(cutoff_time),
        )
        late = tuple(
            item for item in self.ledger.entries_through(through_sequence)
            if item.evidence.knowledge_time <= cutoff_time
            and (
                item.sequence > parent.through_sequence
                or item.evidence.knowledge_time > parent.cutoff
            )
        )

        affected: Dict[str, set] = {}
        for item in late:
            evidence = item.evidence
            for interval in _affected_intervals(
                evidence, self.policy, parent.report_start, parent.report_end
            ):
                affected.setdefault(evidence.site_id, set()).add(interval)

        entries: Dict[RecordKey, StationEntry] = {}
        recomputed: List[RecordKey] = []
        dirty = {
            (site_id, interval)
            for site_id, site_intervals in affected.items()
            for interval in site_intervals
        }
        for key, entry in parent.entries.items():
            if not self.policy.reuse_unchanged_entries:
                entries[key] = entry
            elif (key.site_id, key.interval) not in dirty:
                entries[key] = entry

        if affected:
            all_entries = self._compute(
                parent.report_start, parent.report_end, cutoff_time,
                through_sequence,
                only_sites=set(affected),
                only_intervals=affected,
            )
        else:
            all_entries = {}
        for key in sorted(all_entries):
            entry = all_entries[key]
            if parent.entries.get(key) == entry and key not in dirty:
                continue
            entries[key] = entry
            recomputed.append(key)

        version = ReportVersion(
            report_id=report_id,
            kind=VersionKind.SUPPLEMENT,
            cutoff=cutoff_time,
            report_start=parent.report_start,
            report_end=parent.report_end,
            interval=parent.interval,
            parent_id=parent_id,
            through_sequence=through_sequence,
            entries=entries,
            recomputed_keys=tuple(sorted(recomputed)),
            late_evidence=tuple(item.evidence.evidence_id for item in late),
        )
        self._versions[report_id] = version
        self._order.append(report_id)
        return version

    def _compute(
        self,
        start: datetime,
        end: datetime,
        cutoff: datetime,
        through_sequence: int,
        only_sites: Optional[set] = None,
        only_intervals: Optional[Mapping[str, set]] = None,
    ) -> Dict[RecordKey, StationEntry]:
        policy = self.policy
        intervals = policy.intervals(start, end)
        evidence = [
            item.evidence for item in self.ledger.entries_through(through_sequence)
            if item.evidence.knowledge_time <= cutoff
            and _touches(item.evidence, start, end)
        ]
        sites: Dict[str, Dict[str, List[Evidence]]] = {}
        for item in evidence:
            sites.setdefault(item.site_id, {}).setdefault(item.kind.value, []).append(item)

        entries: Dict[RecordKey, StationEntry] = {}
        for site_id in sorted(sites):
            if only_sites is not None and site_id not in only_sites:
                continue
            groups = sites[site_id]
            tickets = tuple(groups.get(EvidenceKind.TICKET.value, ()))
            receipts = tuple(groups.get(EvidenceKind.RECEIPT.value, ()))
            generations = tuple(groups.get(EvidenceKind.GENERATION.value, ()))
            samples = tuple(groups.get(EvidenceKind.SAMPLE.value, ()))
            labels = _labels_for(tickets, receipts, samples, policy.default_label)
            for label in labels:
                label_tickets = tuple(
                    t for t in tickets
                    if _resolved_label(t.label, policy.default_label) == label
                )
                label_receipts = tuple(
                    r for r in receipts
                    if _resolved_label(r.label, policy.default_label) == label
                )
                label_samples = tuple(
                    s for s in samples
                    if _resolved_label(s.label, policy.default_label) == label
                )
                for interval in intervals:
                    if only_intervals is not None:
                        allowed = only_intervals.get(site_id, set())
                        if interval not in allowed:
                            continue
                    entry = _resolve_entry(
                        site_id, label, interval, label_tickets, label_receipts,
                        generations, label_samples, policy,
                    )
                    entries[entry.key] = entry
        return entries
