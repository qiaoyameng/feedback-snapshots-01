"""Coverage algebra and receipt evidence rules.

A consumer's coverage is a set of inclusive date intervals derived from the
approval ledger.  Receipts are applied in ``recorded_at`` order:

* ``approve`` adds its range.
* ``cancel`` subtracts its range.

That ordering is the whole point of the drill: a cancellation recorded later
than an approval removes the earlier permission even when the approval itself
is still present.  Receipts that lack provenance evidence never contribute.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Iterable

from .archive import Receipt

Interval = tuple[date, date]


def _day(value: str) -> date:
    return date.fromisoformat(value[:10])


def _plus_one(value: date) -> date:
    return value + timedelta(days=1)


def _minus_one(value: date) -> date:
    return value - timedelta(days=1)


def normalise(intervals: Iterable[Interval]) -> list[Interval]:
    ordered = sorted((min(a, b), max(a, b)) for a, b in intervals)
    merged: list[Interval] = []
    for start, end in ordered:
        if not merged or start > _plus_one(merged[-1][1]):
            merged.append((start, end))
        else:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
    return merged


def add(intervals: list[Interval], span: Interval) -> list[Interval]:
    return normalise([*intervals, span])


def subtract(intervals: list[Interval], span: Interval) -> list[Interval]:
    start, end = span
    result: list[Interval] = []
    for existing_start, existing_end in intervals:
        if end < existing_start or start > existing_end:
            result.append((existing_start, existing_end))
            continue
        if existing_start < start:
            result.append((existing_start, min(existing_end, _minus_one(start))))
        if existing_end > end:
            result.append((max(existing_start, _plus_one(end)), existing_end))
    return normalise(result)


def covers(intervals: list[Interval], span: Interval) -> bool:
    start, end = span
    return any(a <= start and end <= b for a, b in intervals)


def uncovered(intervals: list[Interval], span: Interval) -> list[Interval]:
    """Return the parts of ``span`` not covered by ``intervals``."""

    remaining = [span]
    for covered_start, covered_end in intervals:
        next_remaining: list[Interval] = []
        for part_start, part_end in remaining:
            if covered_end < part_start or covered_start > part_end:
                next_remaining.append((part_start, part_end))
                continue
            if part_start < covered_start:
                next_remaining.append(
                    (part_start, min(part_end, _minus_one(covered_start)))
                )
            if part_end > covered_end:
                next_remaining.append(
                    (max(part_start, _plus_one(covered_end)), part_end)
                )
        remaining = next_remaining
    return normalise(remaining)


def span_list(intervals: Iterable[Interval]) -> list[dict[str, str]]:
    return [{"from": a.isoformat(), "until": b.isoformat()} for a, b in intervals]


@dataclass(frozen=True)
class EvidenceIssue:
    receipt_id: str
    consumer: str
    reason: str


@dataclass
class CoverageState:
    consumer: str
    intervals: list[Interval] = field(default_factory=list)
    approved: list[Interval] = field(default_factory=list)
    cancelled: list[Interval] = field(default_factory=list)
    applied: list[str] = field(default_factory=list)
    issues: list[EvidenceIssue] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "consumer": self.consumer,
            "covered": span_list(self.intervals),
            "approved": span_list(self.approved),
            "cancelled": span_list(self.cancelled),
            "applied_receipts": self.applied,
            "evidence_issues": [
                {"receipt_id": i.receipt_id, "reason": i.reason} for i in self.issues
            ],
        }


def receipt_evidence_issue(
    receipt: Receipt, provenance: dict | None, as_of: date
) -> str | None:
    """Return why a receipt is not admissible evidence, or ``None``."""

    if receipt.schema_version != "1.0":
        return f"receipt schema_version {receipt.schema_version!r} is not signed v1.0"
    if receipt.kind not in ("approve", "cancel"):
        return f"unknown receipt kind {receipt.kind!r}"
    try:
        recorded = _day(receipt.recorded_at)
        start = _day(receipt.range_start)
        end = _day(receipt.range_end)
    except ValueError:
        return "receipt has an unparsable date"
    if start > end:
        return "receipt range start is after range end"
    if recorded > as_of:
        return f"receipt recorded {recorded} after decision date {as_of}"
    if provenance is None:
        return "no provenance record for receipt"
    if provenance.get("receipt_id") != receipt.receipt_id:
        return "provenance record does not match receipt id"
    if not provenance.get("signer"):
        return "provenance has no signer"
    if not provenance.get("signature"):
        return "provenance has no signature"
    if provenance.get("schema_version") != "1.0":
        return "provenance schema_version is not signed v1.0"
    signed_at = provenance.get("signed_at")
    if not signed_at:
        return "provenance has no signature timestamp"
    if _day(str(signed_at)) > recorded:
        return "signature timestamp is later than receipt recording"
    return None


def build_coverage(
    receipts: Iterable[Receipt],
    provenance: dict[str, dict],
    *,
    as_of: date,
) -> dict[str, CoverageState]:
    states: dict[str, CoverageState] = {}
    admissible: list[Receipt] = []
    for receipt in receipts:
        state = states.setdefault(receipt.consumer, CoverageState(receipt.consumer))
        issue = receipt_evidence_issue(
            receipt, provenance.get(receipt.receipt_id), as_of
        )
        if issue is not None:
            state.issues.append(EvidenceIssue(receipt.receipt_id, receipt.consumer, issue))
            continue
        admissible.append(receipt)

    for receipt in sorted(admissible, key=lambda r: (r.recorded_at, r.receipt_id)):
        state = states.setdefault(receipt.consumer, CoverageState(receipt.consumer))
        span = (_day(receipt.range_start), _day(receipt.range_end))
        if receipt.kind == "approve":
            state.approved = add(state.approved, span)
            state.intervals = add(state.intervals, span)
        else:
            state.cancelled = add(state.cancelled, span)
            state.intervals = subtract(state.intervals, span)
        state.applied.append(receipt.receipt_id)
    return states
