"""Pure fold over the event log.

``LedgerState`` holds no I/O logic: feeding it the same ordered events always
yields the same books.  Positions live in nested ``activity -> month -> step``
maps, so replacing one activity's month touches only that bucket and never
scans an unrelated activity body.  :attr:`positions` exposes the same data as
a flat ``(activity, month, step)`` mapping for callers and comparisons.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from .decimals import ZERO, quantize
from .models import (
    LEGACY_STEP,
    ApprovalIssueEvent,
    CorrectionEvent,
    Event,
    LegacyIssueEvent,
    MoveMonthEvent,
    RefundEvent,
    ReissueEvent,
    ResignEvent,
    StepShare,
)

PositionKey = tuple[str, str, str]
MonthBook = dict[str, Decimal]
ActivityBook = dict[str, MonthBook]


class LedgerError(RuntimeError):
    """Raised when an event would produce an impossible book."""


@dataclass
class LedgerState:
    accounts: dict[str, ActivityBook] = field(default_factory=dict)
    applied_ids: set[str] = field(default_factory=set)
    events_applied: int = 0
    events_duplicated: int = 0

    @property
    def positions(self) -> dict[PositionKey, Decimal]:
        return {
            (activity, month, step): amount
            for activity, months in self.accounts.items()
            for month, steps in months.items()
            for step, amount in steps.items()
        }

    def apply(self, event: Event) -> bool:
        """Apply one event.

        Returns ``True`` when it changed the book, ``False`` when the
        ``event_id`` was already applied (a redelivered envelope).
        """
        if event.event_id in self.applied_ids:
            self.events_duplicated += 1
            return False
        self.applied_ids.add(event.event_id)
        self.events_applied += 1
        handler_name = self._HANDLERS.get(event.kind)
        if handler_name is None:
            raise LedgerError(f"cannot apply unknown event kind {event.kind!r}")
        getattr(self, handler_name)(event)
        return True

    def replay(self, events: list[Event]) -> None:
        for event in events:
            self.apply(event)

    _HANDLERS = {
        "legacy_issue": "_apply_legacy_issue",
        "approval_issue": "_apply_full_replace",
        "resign": "_apply_full_replace",
        "reissue": "_apply_full_replace",
        "correction": "_apply_correction",
        "move_month": "_apply_move_month",
        "refund": "_apply_refund",
    }

    def _replace_month(
        self, activity_id: str, month: str, shares: tuple[StepShare, ...]
    ) -> None:
        bucket: MonthBook = {}
        for share in shares:
            amount = quantize(share.amount)
            if amount != ZERO:
                bucket[share.step] = amount
        if bucket:
            self.accounts.setdefault(activity_id, {})[month] = bucket
        else:
            self.accounts.get(activity_id, {}).pop(month, None)
            self._prune_activity(activity_id)

    def _prune_activity(self, activity_id: str) -> None:
        book = self.accounts.get(activity_id)
        if book is None:
            return
        empty_months = [month for month, steps in book.items() if not steps]
        for month in empty_months:
            del book[month]
        if not book:
            del self.accounts[activity_id]

    def _apply_legacy_issue(self, event: LegacyIssueEvent) -> None:
        amount = quantize(event.amount)
        book = self.accounts.setdefault(event.activity_id, {})
        month_book = book.setdefault(event.month, {})
        if amount >= ZERO:
            if amount == ZERO:
                month_book.pop(LEGACY_STEP, None)
            else:
                month_book[LEGACY_STEP] = amount
            self._prune_activity(event.activity_id)
            return
        current = month_book.get(LEGACY_STEP, ZERO)
        refund = -amount
        if refund > current:
            raise LedgerError(
                f"legacy refund {refund} exceeds position {current} "
                f"for activity {event.activity_id!r} month {event.month!r}"
            )
        remaining = current - refund
        if remaining == ZERO:
            month_book.pop(LEGACY_STEP, None)
        else:
            month_book[LEGACY_STEP] = remaining
        self._prune_activity(event.activity_id)

    def _apply_full_replace(
        self,
        event: ApprovalIssueEvent | ResignEvent | ReissueEvent,
    ) -> None:
        self._replace_month(event.activity_id, event.month, event.shares)

    def _apply_correction(self, event: CorrectionEvent) -> None:
        self._replace_month(
            event.activity_id, event.target_month, event.shares
        )

    def _apply_move_month(self, event: MoveMonthEvent) -> None:
        source = self.accounts.get(event.activity_id, {}).get(event.month, {})
        target = self.accounts.setdefault(event.activity_id, {}).setdefault(
            event.target_month, {}
        )
        for step in event.steps:
            amount = source.pop(step, ZERO)
            if amount == ZERO:
                raise LedgerError(
                    f"step {step!r} has no position in month {event.month!r} "
                    f"for activity {event.activity_id!r}"
                )
            target[step] = target.get(step, ZERO) + amount
        self._prune_activity(event.activity_id)

    def _apply_refund(self, event: RefundEvent) -> None:
        bucket = self.accounts.get(event.activity_id, {}).get(event.month, {})
        for share in event.shares:
            current = bucket.get(share.step, ZERO)
            refund = quantize(share.amount)
            if refund > current:
                raise LedgerError(
                    f"refund {refund} exceeds position {current} at "
                    f"{(event.activity_id, event.month, share.step)}"
                )
            remaining = current - refund
            if remaining == ZERO:
                bucket.pop(share.step, None)
            else:
                bucket[share.step] = remaining
        self._prune_activity(event.activity_id)

    def activity_months(self, activity_id: str) -> dict[str, MonthBook]:
        book = self.accounts.get(activity_id, {})
        return {
            month: dict(steps)
            for month, steps in book.items()
            if steps
        }

    def month_report(self, month: str) -> dict[str, MonthBook]:
        report = {
            activity: dict(steps)
            for activity, months in sorted(self.accounts.items())
            if (steps := months.get(month))
        }
        return report

    def activity_total(self, activity_id: str) -> Decimal:
        return quantize(
            sum(
                (
                    amount
                    for steps in self.accounts.get(activity_id, {}).values()
                    for amount in steps.values()
                ),
                ZERO,
            )
        )

    def month_total(self, month: str) -> Decimal:
        return quantize(
            sum(
                (
                    amount
                    for months in self.accounts.values()
                    for amount in months.get(month, {}).values()
                ),
                ZERO,
            )
        )


def fold_events(events: list[Event]) -> LedgerState:
    state = LedgerState()
    state.replay(events)
    return state
