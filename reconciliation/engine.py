"""Pure reconciliation rules and the service facade.

Core invariants enforced here:

* Gaps are reported as ``pending`` figures; the engine never invents a business
  order to make totals match (the old fabricated 5-item order is only ever kept
  as a marked legacy adjustment).
* Duplicate deliveries sharing a business key are counted once.
* Late revisions supersede the previous value of the same record key instead of
  being added on top of it.
* Scope that nobody confirmed yields ``scope_pending`` even when an arithmetic
  gap exists.
* Receiving more than the adopted paper edition prints is a discrepancy
  conflict; receiving less with confirmed scope is a supplement gap.
* Coverage is scoped per slip; a batch covered for slip A never confirms the
  same intersection batch for slip B.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from .model import (
    CoverageVoucher,
    ExcludedItem,
    IncomingItem,
    LineResult,
    OverlapResult,
    OverlapRow,
    PaperEdition,
    CountedItem,
    ReportStatus,
)
from .windows import DateWindow


@dataclass(frozen=True)
class Adjudication:
    status: ReportStatus
    pending: int | None
    arithmetic_gap: int | None
    conflict_delta: int | None
    reasons: tuple[str, ...]


def adjudicate(
    *,
    paper_total: int | None,
    actual: int,
    scope_confirmed: bool,
    coverage_complete: bool = True,
) -> Adjudication:
    """Apply the status decision table for one scope."""
    arithmetic_gap = None if paper_total is None else paper_total - actual

    if not scope_confirmed:
        return Adjudication(
            status=ReportStatus.SCOPE_PENDING,
            pending=None,
            arithmetic_gap=arithmetic_gap,
            conflict_delta=None,
            reasons=("scope_not_confirmed",),
        )

    if paper_total is None:
        return Adjudication(
            status=ReportStatus.CONFIRMED,
            pending=0,
            arithmetic_gap=None,
            conflict_delta=None,
            reasons=("no_paper_total",),
        )

    if actual > paper_total:
        return Adjudication(
            status=ReportStatus.DISCREPANCY_CONFLICT,
            pending=arithmetic_gap,
            arithmetic_gap=arithmetic_gap,
            conflict_delta=actual - paper_total,
            reasons=("actual_exceeds_paper_edition",),
        )

    if arithmetic_gap == 0:
        return Adjudication(
            status=ReportStatus.CONFIRMED,
            pending=0,
            arithmetic_gap=0,
            conflict_delta=0,
            reasons=("totals_match",),
        )

    reasons = ["coverage_incomplete" if not coverage_complete else "missing_arrivals"]
    return Adjudication(
        status=ReportStatus.PENDING_SUPPLEMENT,
        pending=arithmetic_gap,
        arithmetic_gap=arithmetic_gap,
        conflict_delta=0,
        reasons=tuple(reasons),
    )


class Reconciler:
    """Stateless rule engine: deduplication, revision resolution, adjudication."""

    @staticmethod
    def dedup_incoming(
        items: Sequence[IncomingItem],
    ) -> tuple[list[IncomingItem], list[ExcludedItem]]:
        """Collapse repeated deliveries of the same business key.

        The winner is the valid record with the highest revision/event sequence
        (deterministic tie-break by item id).  Every loser is reported as an
        excluded duplicate so the audit trail stays complete.
        """
        groups: dict[str, list[IncomingItem]] = {}
        for item in items:
            groups.setdefault(item.business_key, []).append(item)

        canonical: list[IncomingItem] = []
        excluded: list[ExcludedItem] = []
        for business_key in sorted(groups):
            group = groups[business_key]
            winner = max(
                group,
                key=lambda item: (
                    1 if item.valid else 0,
                    item.revision,
                    item.event_seq,
                    item.item_id,
                ),
            )
            canonical.append(winner)
            for loser in group:
                if loser.item_id == winner.item_id:
                    continue
                excluded.append(
                    ExcludedItem(
                        key=business_key,
                        source_id=loser.item_id,
                        quantity=loser.quantity,
                        reason="duplicate",
                        kept_id=winner.item_id,
                    )
                )
        canonical.sort(key=lambda item: (item.day.isoformat(), item.item_id))
        return canonical, excluded

    @staticmethod
    def resolve_voucher_revisions(
        vouchers: Sequence[CoverageVoucher],
    ) -> tuple[list[CoverageVoucher], list[ExcludedItem]]:
        """Keep only the latest revision of each record key.

        Older revisions are superseded (not summed); a late revision changing
        4 to 6 therefore replaces 4 with 6.
        """
        groups: dict[str, list[CoverageVoucher]] = {}
        for voucher in vouchers:
            groups.setdefault(voucher.record_key, []).append(voucher)

        canonical: list[CoverageVoucher] = []
        excluded: list[ExcludedItem] = []
        for record_key in sorted(groups):
            group = groups[record_key]
            winner = max(
                group,
                key=lambda voucher: (
                    voucher.revision,
                    voucher.event_seq,
                    voucher.voucher_id,
                ),
            )
            canonical.append(winner)
            for loser in group:
                if loser.voucher_id == winner.voucher_id:
                    continue
                excluded.append(
                    ExcludedItem(
                        key=record_key,
                        source_id=loser.voucher_id,
                        quantity=loser.quantity,
                        reason="superseded_revision",
                        kept_id=winner.voucher_id,
                    )
                )
        canonical.sort(key=lambda voucher: (voucher.day.isoformat(), voucher.voucher_id))
        return canonical, excluded

    @staticmethod
    def build_line(
        *,
        scope: str,
        scope_label: str,
        actual: int,
        paper_edition: PaperEdition | None = None,
        paper_total: int | None = None,
        scope_confirmed: bool = True,
        coverage_complete: bool = True,
        counted: Sequence[CountedItem] = (),
        excluded: Sequence[ExcludedItem] = (),
        uncovered_keys: Sequence[str] = (),
        extra_reasons: Sequence[str] = (),
    ) -> LineResult:
        total = paper_edition.printed_total if paper_edition is not None else paper_total
        decision = adjudicate(
            paper_total=total,
            actual=actual,
            scope_confirmed=scope_confirmed,
            coverage_complete=coverage_complete,
        )
        reasons = tuple(extra_reasons) + decision.reasons
        return LineResult(
            scope=scope,
            scope_label=scope_label,
            status=decision.status,
            actual=actual,
            scope_confirmed=scope_confirmed,
            coverage_complete=coverage_complete,
            paper_edition_id=paper_edition.edition_id if paper_edition else None,
            paper_total=total,
            pending=decision.pending,
            arithmetic_gap=decision.arithmetic_gap,
            conflict_delta=decision.conflict_delta,
            counted=tuple(counted),
            excluded=tuple(excluded),
            uncovered_keys=tuple(uncovered_keys),
            reasons=tuple(dict.fromkeys(reasons)),
        )

    def reconcile_day(
        self,
        *,
        scope: str,
        scope_label: str,
        confirmations: Sequence[IncomingItem],
        paper_edition: PaperEdition | None = None,
        paper_total: int | None = None,
        scope_confirmed: bool = True,
        coverage_complete: bool = True,
    ) -> LineResult:
        canonical, excluded = self.dedup_incoming(confirmations)
        counted = [
            CountedItem(
                key=item.business_key,
                quantity=item.quantity,
                source_ids=(item.confirmation_id or item.item_id, item.item_id),
                day=item.day,
                revision=item.revision,
            )
            for item in canonical
        ]
        actual = sum(item.quantity for item in canonical)
        return self.build_line(
            scope=scope,
            scope_label=scope_label,
            actual=actual,
            paper_edition=paper_edition,
            paper_total=paper_total,
            scope_confirmed=scope_confirmed,
            coverage_complete=coverage_complete,
            counted=counted,
            excluded=excluded,
        )

    def reconcile_slip(
        self,
        slip: PaperEdition,
        vouchers: Sequence[CoverageVoucher],
    ) -> LineResult:
        """Reconcile one paper slip using only its own scoped vouchers."""
        scoped = [
            voucher
            for voucher in vouchers
            if voucher.slip_id == slip.slip_id and slip.window.contains(voucher.day)
        ]
        canonical, superseded = self.resolve_voucher_revisions(scoped)
        counted = [
            CountedItem(
                key=voucher.record_key,
                quantity=voucher.quantity,
                source_ids=(voucher.voucher_id,),
                day=voucher.day,
                revision=voucher.revision,
            )
            for voucher in canonical
        ]
        covered_keys = {voucher.record_key for voucher in canonical}
        covered_batch_keys = {
            voucher.covers_batch for voucher in canonical if voucher.covers_batch
        }
        uncovered = tuple(
            batch.batch_key
            for batch in slip.batches
            if batch.batch_key not in covered_keys
            and batch.batch_key not in covered_batch_keys
        )
        actual = sum(voucher.quantity for voucher in canonical)
        return self.build_line(
            scope=f"slip:{slip.slip_id}",
            scope_label=slip.slip_name,
            actual=actual,
            paper_edition=slip,
            scope_confirmed=True,
            coverage_complete=not uncovered,
            counted=counted,
            excluded=superseded,
            uncovered_keys=uncovered,
        )

    @staticmethod
    def analyze_overlap(
        slip_a: PaperEdition,
        slip_b: PaperEdition,
        vouchers: Sequence[CoverageVoucher],
    ) -> OverlapResult:
        """Compare shared batches in the window intersection.

        A shared batch is confirmed for the intersection only when BOTH slips
        have their own scoped, current-revision coverage for it.
        """
        intersection: DateWindow | None = slip_a.window.intersection(slip_b.window)
        if intersection is None:
            raise ValueError("paper slip windows do not overlap")

        batches_a = {batch.batch_key: batch for batch in slip_a.batches}
        batches_b = {batch.batch_key: batch for batch in slip_b.batches}
        shared_keys = sorted(set(batches_a) & set(batches_b))

        def coverage_for(slip: PaperEdition, batch_key: str) -> str:
            matching = [
                voucher
                for voucher in vouchers
                if voucher.slip_id == slip.slip_id
                and (voucher.record_key == batch_key or voucher.covers_batch == batch_key)
                and slip.window.contains(voucher.day)
            ]
            if not matching:
                return "missing"
            latest = max(matching, key=lambda v: (v.revision, v.event_seq, v.voucher_id))
            return f"covered:{latest.voucher_id}:qty{latest.quantity}"

        rows: list[OverlapRow] = []
        all_confirmed = True
        for key in shared_keys:
            batch_a = batches_a[key]
            batch_b = batches_b[key]
            if batch_a.day != batch_b.day or batch_a.quantity != batch_b.quantity:
                raise ValueError(f"shared batch {key!r} is printed inconsistently")
            coverage = {
                slip_a.slip_id: coverage_for(slip_a, key),
                slip_b.slip_id: coverage_for(slip_b, key),
            }
            confirmed = all(value.startswith("covered:") for value in coverage.values())
            all_confirmed = all_confirmed and confirmed
            rows.append(
                OverlapRow(
                    batch_key=key,
                    day=batch_a.day,
                    quantity=batch_a.quantity,
                    coverage=coverage,
                    confirmed=confirmed,
                )
            )
        return OverlapResult(
            slip_ids=(slip_a.slip_id, slip_b.slip_id),
            window=intersection,
            rows=tuple(rows),
            confirmed=all_confirmed,
        )


class ReconciliationService(Reconciler):
    """Facade combining the rule engine with versioned persistence."""

    def __init__(self, repository: VersionRepository | None = None) -> None:
        self.repository = repository

    def publish(self, report: ReportVersion, *, idempotency_key: str | None = None):
        if self.repository is None:
            return report, True
        return self.repository.save_version(report, idempotency_key=idempotency_key)
