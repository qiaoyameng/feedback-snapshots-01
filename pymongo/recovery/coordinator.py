"""Coordinator that ties journal, cache, store and diagnostics together."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from pymongo.recovery.diagnostics import (
    BRANCH_WRITE_COMPLETED,
    RecoveryDiagnostics,
    RecoveryPlan,
    RecoveryPlanner,
    apply_branch,
)
from pymongo.recovery.model import AmbiguousRecoveryError, EventState, utc_now

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from typing import Any

    from pymongo.recovery.diagnostics import RecoveryReport
    from pymongo.recovery.journal import RecoveryJournal
    from pymongo.recovery.model import EventKey, IncomingEvent, RecoveryBranch
    from pymongo.recovery.store import BusinessStore, PersistenceCache, WriteOutcome

BatchRef = tuple[int, int]


@dataclass(frozen=True)
class Archive:
    """Immutable snapshot of the facts as they were before recovery writes."""

    created_at: datetime
    journal_snapshot: Mapping[str, Any]
    report_snapshot: Mapping[str, Any]

    def event_facts(self, event_id: str) -> list[Mapping[str, Any]]:
        return [
            entry for entry in self.journal_snapshot["entries"] if entry["event_id"] == event_id
        ]

    def to_dict(self) -> dict[str, Any]:
        return {
            "created_at": self.created_at.isoformat(),
            "journal": self.journal_snapshot,
            "report": self.report_snapshot,
        }

    def save(self, path: str) -> None:
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(self.to_dict(), handle, indent=2, default=str)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Archive:
        return cls(
            created_at=datetime.fromisoformat(data["created_at"]),
            journal_snapshot=data["journal"],
            report_snapshot=data["report"],
        )

    @classmethod
    def load(cls, path: str) -> Archive:
        with open(path, encoding="utf-8") as handle:
            return cls.from_dict(json.load(handle))


@dataclass
class RecoveryResult:
    """Outcome of one recovery run."""

    original_archive: Archive
    final_report: RecoveryReport
    branch_outcomes: Mapping[EventKey, list[WriteOutcome]]
    plan: RecoveryPlan


class RecoveryCoordinator:
    """Single entry point for recording, diagnosing and recovering a sync."""

    def __init__(
        self,
        journal: RecoveryJournal,
        cache: PersistenceCache,
        store: BusinessStore,
    ) -> None:
        self._journal = journal
        self._cache = cache
        self._store = store
        self._diagnostics = RecoveryDiagnostics(journal, cache, store)

    def deliver(self, event: IncomingEvent) -> None:
        self._journal.record_delivery(event)

    def mark_consumed(self, key: EventKey) -> None:
        self._journal.mark_consumed(key)

    def mark_write_attempted(self, key: EventKey) -> None:
        self._journal.mark_write_attempted(key)

    def confirm_receipt(self, key: EventKey) -> None:
        self._journal.confirm_receipt(key)
        self._cache.remember_event(self._journal.event(key))

    def diagnose(self, batch_refs: Iterable[BatchRef] | None = None) -> RecoveryReport:
        return self._diagnostics.diagnose(batch_refs)

    def backfill_receipt(self, key: EventKey) -> tuple[RecoveryReport, str]:
        """Record a receipt that arrived after the diagnostic run.

        Returns the refreshed report and the name of the ambiguity branch
        the receipt confirms. A receipt proves the write committed, so an
        :data:`~pymongo.recovery.model.EventState.UNKNOWN` event resolves to
        the ``write_completed`` branch. An already-resolved event returns an
        empty branch name.
        """
        was_unknown = self._journal.state(key)
        self.confirm_receipt(key)
        confirmed = BRANCH_WRITE_COMPLETED if was_unknown is EventState.UNKNOWN else ""
        return self.diagnose(), confirmed

    def recover(
        self,
        branch_choices: Mapping[EventKey, str] | None = None,
    ) -> RecoveryResult:
        """Apply idempotent recovery writes.

        :param branch_choices: Maps each ambiguous event key to one of the
            branch names in its :class:`RecoveryBranch` list. Required when
            the report contains ambiguous events; otherwise
            :class:`~pymongo.recovery.model.AmbiguousRecoveryError` is
            raised before any write is attempted.
        """
        report = self.diagnose()
        archive = Archive(
            created_at=utc_now(),
            journal_snapshot=self._journal.snapshot(),
            report_snapshot=report.as_dict(),
        )
        branch_outcomes: dict[EventKey, list[WriteOutcome]] = {}
        ambiguous = report.ambiguous()
        unresolved: dict[EventKey, tuple[RecoveryBranch, RecoveryBranch]] = {}
        selections: dict[EventKey, RecoveryBranch] = {}
        for status in ambiguous:
            key = status.event.key
            choice = (branch_choices or {}).get(key)
            if choice is None:
                unresolved[key] = (status.branches[0], status.branches[1])
                continue
            selections[key] = self._select_branch(status.branches, key, choice)
        if unresolved:
            raise AmbiguousRecoveryError(unresolved)
        for key, branch in selections.items():
            branch_outcomes[key] = apply_branch(branch, self._store, self._cache, self._journal)
        refreshed = self.diagnose()
        plan = RecoveryPlanner().plan(refreshed)
        plan.apply(self._store, self._cache, self._journal)
        final_report = self.diagnose()
        return RecoveryResult(
            original_archive=archive,
            final_report=final_report,
            branch_outcomes=branch_outcomes,
            plan=plan,
        )

    @staticmethod
    def _select_branch(
        branches: list[RecoveryBranch], key: EventKey, choice: str
    ) -> RecoveryBranch:
        for branch in branches:
            if branch.name == choice:
                return branch
        valid = ", ".join(branch.name for branch in branches)
        raise ValueError(f"unknown branch {choice!r} for {key.event_id}; choose one of {valid}")
