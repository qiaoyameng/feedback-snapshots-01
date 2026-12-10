"""Ledger state machine: migration booking, publication, suspension and corrections.

The ledger keeps two layers that must never be conflated:

* immutable :class:`LedgerSnapshot` versions -- the historical books keep the
  original allocation even after later approvals or cross-month corrections;
* the mutable latest group states -- a formal all-zero-weight approval suspends
  the affected group there while every other group stays publishable.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from typing import Optional, Sequence

from .allocate import Allocation, ZeroWeightGroupError, allocate_cents
from .ingest import InboxRegistry
from .models import (
    POSTING_ACTIVE,
    POSTING_SUSPENDED,
    STATUS_CONFIRMED,
    STATUS_PUBLISHED,
    STATUS_SUSPENDED,
    Correction,
    GroupSource,
    GroupState,
    LedgerEvent,
    LedgerSnapshot,
    PendingAmount,
    Posting,
    Receipt,
    ZeroWeightApproval,
)
from .tables import WorkbookExtraction


@dataclass
class PublishResult:
    version: int
    snapshot: Optional[LedgerSnapshot]
    published_group_ids: list[str]
    blocked_group_ids: list[str]
    note: str = ""


def postings_for_group(
    group: GroupSource,
    *,
    version: int = 1,
    status: str = POSTING_ACTIVE,
    allocation: Optional[Allocation] = None,
) -> list[Posting]:
    """Build provenance-rich postings for one source group."""
    if group.amount_cents is None:
        return []
    if allocation is None:
        allocation = allocate_cents(group.amount_cents, group.weights)

    postings: list[Posting] = []
    for detail, amount_cents, extra_cents, is_tail in zip(
        group.details,
        allocation.amounts_cents,
        allocation.extra_cents,
        [index in allocation.tail_indices for index in range(len(group.details))],
    ):
        postings.append(
            Posting(
                group_id=group.group_id,
                period=group.period,
                line_no=detail.line_no,
                item=detail.item,
                amount_cents=amount_cents,
                weight=str(detail.weight),
                source_seq=detail.source_seq,
                is_tail_cent=is_tail,
                extra_cents=extra_cents,
                source_file=group.file_name,
                source_sheet=group.sheet,
                original_amount_cell=group.anchor.coordinate,
                original_amount_ref=group.anchor.source_ref,
                detail_position=detail.position_ref,
                detail_cell=detail.item_cell,
                line_no_cell=detail.line_no_cell,
                weight_cell=detail.weight_cell,
                status=status,
                ledger_version=version,
            )
        )
    return postings


class Ledger:
    """Claims-period ledger with immutable published snapshots."""

    def __init__(self, period: str) -> None:
        self.period = period
        self.registry = InboxRegistry()
        self.groups: dict[str, GroupState] = {}
        self.pending: list[PendingAmount] = []
        self.snapshots: list[LedgerSnapshot] = []
        self.corrections: list[Correction] = []
        self.events: list[LedgerEvent] = []
        self.mirror_extractions: list = []

    def add_event(self, at: str, kind: str, message: str, **payload: object) -> LedgerEvent:
        event = LedgerEvent(at=at, kind=kind, message=message, payload=dict(payload))
        self.events.append(event)
        return event

    def add_pending(self, pending: PendingAmount) -> None:
        self.pending.append(pending)

    def add_source_group(self, group: GroupSource, *, at: str = "") -> GroupState:
        if group.group_id in self.groups:
            raise ValueError(f"duplicate group {group.group_id} in ledger {self.period}")
        state = GroupState(
            group_id=group.group_id,
            period=group.period or self.period,
            source=group,
            status=STATUS_CONFIRMED,
            weights=list(group.weights),
        )
        try:
            state.postings = postings_for_group(group)
        except ZeroWeightGroupError:
            state.status = STATUS_SUSPENDED
            state.suspension_reason = "源表权重全零"
        self.groups[group.group_id] = state
        self.add_event(
            at or "",
            "group_confirmed",
            f"分组 {group.group_id} 完成迁移分摊，原金额格 {group.anchor.sheet_ref}",
            group_id=group.group_id,
            amount_cents=group.amount_cents,
            posting_count=len(state.postings),
        )
        return state

    def apply_workbook_extraction(
        self,
        extraction: WorkbookExtraction,
        *,
        source_sheet: Optional[str] = None,
        at: str = "",
        keep_mirrors: bool = True,
    ) -> list[PendingAmount]:
        """Book the authoritative sheet and hold mirror-sheet blanks pending."""
        primary = extraction.sheet(source_sheet) if source_sheet else extraction.sheets[0]
        new_pending: list[PendingAmount] = []

        for group in primary.groups:
            if group.is_missing_amount:
                self.add_pending(
                    PendingAmount(
                        period=group.period or self.period,
                        file_name=group.file_name,
                        sheet=group.sheet,
                        cell=group.anchor.coordinate,
                        row=group.anchor.row,
                        line_no=group.details[0].line_no if group.details else "",
                        item=group.details[0].item if group.details else "",
                        reason="主来源工作页原金额格为空，保留为待确认",
                        source_ref=group.anchor.source_ref,
                    )
                )
                new_pending.append(self.pending[-1])
            else:
                self.add_source_group(group, at=at)

        for sheet_extraction in extraction.sheets:
            if sheet_extraction is primary:
                continue
            if keep_mirrors:
                self.mirror_extractions.append(sheet_extraction)
            for pending in sheet_extraction.pending:
                self.add_pending(pending)
                new_pending.append(pending)

        for pending in primary.pending:
            if pending not in new_pending:
                self.add_pending(pending)
                new_pending.append(pending)
        return new_pending

    def register_receipt(
        self,
        *,
        receipt_id: str,
        path: str,
        received_at: str,
        period: Optional[str] = None,
    ) -> Receipt:
        return self.registry.register(
            receipt_id=receipt_id,
            file_name=Path(path).name,
            period=period or self.period,
            received_at=received_at,
            path=path,
        )

    def publish(
        self,
        version: int,
        created_at: str,
        note: str = "",
        group_ids: Optional[Sequence[str]] = None,
    ) -> PublishResult:
        requested = list(group_ids) if group_ids is not None else list(self.groups.keys())
        published: list[str] = []
        blocked: list[str] = []
        postings: list[Posting] = []

        for group_id in requested:
            state = self.groups.get(group_id)
            if state is None:
                blocked.append(group_id)
                continue
            if state.status == STATUS_SUSPENDED or not state.postings:
                blocked.append(group_id)
                continue
            postings.extend(state.postings)
            published.append(group_id)

        if not published:
            return PublishResult(
                version=version,
                snapshot=None,
                published_group_ids=[],
                blocked_group_ids=blocked,
                note=note,
            )

        snapshot = LedgerSnapshot(
            version=version,
            created_at=created_at,
            period=self.period,
            note=note,
            postings=tuple(postings),
            group_statuses={gid: self.groups[gid].status for gid in self.groups},
        )
        self.snapshots.append(snapshot)
        for group_id in published:
            state = self.groups[group_id]
            state.status = STATUS_PUBLISHED
            state.published_version = version
        self.add_event(
            created_at,
            "ledger_published",
            f"发布账本版本 v{version}，包含分组 {published}；挂起/阻塞 {blocked}",
            version=version,
            published=published,
            blocked=blocked,
        )
        return PublishResult(version, snapshot, published, blocked, note)

    def apply_zero_weight_approval(
        self, approval: ZeroWeightApproval, at: Optional[str] = None
    ) -> GroupState:
        state = self.groups[approval.group_id]
        if len(approval.new_weights) != len(state.source.details):
            raise ValueError(
                "approval weight count does not match detail count for "
                f"{approval.group_id}"
            )
        state.weights = [Decimal(str(weight)) for weight in approval.new_weights]
        state.last_postings = [
            replace(posting, status=POSTING_SUSPENDED) for posting in state.postings
        ]
        state.postings = []
        state.status = STATUS_SUSPENDED
        state.suspension_reason = (
            f"正式签批 {approval.approval_id} 将权重改为全零：{approval.reason}"
        )
        state.events.append(
            LedgerEvent(
                at=at or approval.received_at,
                kind="zero_weight_approval",
                message=state.suspension_reason,
                payload={
                    "approval_id": approval.approval_id,
                    "new_weights": list(approval.new_weights),
                    "signer": approval.signer,
                },
            )
        )
        self.add_event(
            at or approval.received_at,
            "group_suspended",
            f"分组 {approval.group_id} 因全零权重签批在最新账挂起，历史快照保持原分摊",
            group_id=approval.group_id,
            approval_id=approval.approval_id,
        )
        return state

    def add_correction(
        self,
        *,
        correction_id: str,
        received_at: str,
        target_period: str,
        group_id: str,
        line_no: str,
        item: str,
        amount_cents: int,
        reason: str,
    ) -> Correction:
        correction = Correction(
            correction_id=correction_id,
            received_at=received_at,
            target_period=target_period,
            group_id=group_id,
            line_no=line_no,
            item=item,
            amount_cents=amount_cents,
            reason=reason,
        )
        self.corrections.append(correction)
        self.add_event(
            received_at,
            "cross_month_correction",
            f"跨月更正 {correction_id} 计入指明的原理赔期间 {target_period}",
            correction_id=correction_id,
            target_period=target_period,
            amount_cents=amount_cents,
        )
        return correction

    def publishable_group_ids(self) -> list[str]:
        return [
            group_id
            for group_id, state in self.groups.items()
            if state.status != STATUS_SUSPENDED and state.postings
        ]

    def snapshot(self, version: int) -> LedgerSnapshot:
        for snapshot in self.snapshots:
            if snapshot.version == version:
                return snapshot
        raise KeyError(f"ledger snapshot v{version} not found")

    def current_postings(self) -> list[Posting]:
        return [
            posting
            for state in self.groups.values()
            for posting in state.postings
        ]

    def snapshots_for_period(self, period: str) -> list[LedgerSnapshot]:
        return [snapshot for snapshot in self.snapshots if snapshot.period == period]

    def original_snapshot(self, period: Optional[str] = None) -> LedgerSnapshot:
        """The first published (historical) ledger for a claims period."""
        period = period or self.period
        period_snapshots = self.snapshots_for_period(period)
        if not period_snapshots:
            raise KeyError(f"no published snapshot for period {period}")
        return min(period_snapshots, key=lambda snapshot: snapshot.version)

    def corrections_for_period(self, period: str) -> list[Correction]:
        return [c for c in self.corrections if c.target_period == period]

    def period_original_total_cents(self, period: Optional[str] = None) -> int:
        return self.original_snapshot(period).total_cents()

    def period_correction_total_cents(self, period: Optional[str] = None) -> int:
        period = period or self.period
        return sum(correction.amount_cents for correction in self.corrections_for_period(period))

    def period_adjusted_total_cents(self, period: Optional[str] = None) -> int:
        """Original historical allocation plus corrections named for the period.

        Cross-month corrections are attributed to the originally designated
        claims period; the frozen historical snapshot itself is never rewritten.
        """
        period = period or self.period
        return (
            self.period_original_total_cents(period)
            + self.period_correction_total_cents(period)
        )

    def latest_snapshot(self, period: Optional[str] = None) -> Optional[LedgerSnapshot]:
        period = period or self.period
        period_snapshots = self.snapshots_for_period(period)
        if not period_snapshots:
            return None
        return max(period_snapshots, key=lambda snapshot: snapshot.version)
