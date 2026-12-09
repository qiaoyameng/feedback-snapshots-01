"""Diagnosis and planning for interrupted syncs.

A diagnostic run issues one batch-scoped store query for exactly the keys
that belong to the cursor batches under investigation, so its cost grows
only with the involved batches and the write receipts processed; unrelated
store history is never scanned.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from pymongo.recovery.model import (
    AmbiguousRecoveryError,
    ConflictingVersionError,
    EventState,
    EventStatus,
    RecoveryAction,
    RecoveryBranch,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from pymongo.recovery.journal import RecoveryJournal
    from pymongo.recovery.model import (
        EventKey,
        IncomingEvent,
        PersistedVersion,
    )
    from pymongo.recovery.store import BusinessStore, PersistenceCache, WriteOutcome

BRANCH_WRITE_COMPLETED = "write_completed"
BRANCH_WRITE_NOT_COMPLETED = "write_not_completed"


@dataclass
class RecoveryReport:
    """Classification of every event version in one diagnostic run."""

    statuses: tuple[EventStatus, ...]
    batch_refs: tuple[tuple[int, int], ...]
    store_queries: int
    receipts_processed: int

    def by_state(self, state: EventState) -> tuple[EventStatus, ...]:
        return tuple(status for status in self.statuses if status.state is state)

    def ambiguous(self) -> tuple[EventStatus, ...]:
        return tuple(status for status in self.statuses if status.branches)

    def as_dict(self) -> dict[str, object]:
        return {
            "batch_refs": [list(ref) for ref in self.batch_refs],
            "store_queries": self.store_queries,
            "receipts_processed": self.receipts_processed,
            "statuses": [
                {
                    "event_id": status.event.event_id,
                    "version": status.event.version,
                    "state": status.state.value,
                    "evidence": list(status.evidence),
                    "branches": [
                        {
                            "name": branch.name,
                            "description": branch.description,
                            "evidence": list(branch.evidence),
                            "actions": [
                                {"kind": action.kind, "reason": action.reason}
                                for action in branch.actions
                            ],
                        }
                        for branch in status.branches
                    ],
                }
                for status in self.statuses
            ],
        }


class RecoveryDiagnostics:
    """Classifies journaled event versions against cache and store facts."""

    def __init__(
        self,
        journal: RecoveryJournal,
        cache: PersistenceCache,
        store: BusinessStore,
    ) -> None:
        self._journal = journal
        self._cache = cache
        self._store = store

    def diagnose(self, batch_refs: Iterable[tuple[int, int]] | None = None) -> RecoveryReport:
        refs = tuple(batch_refs) if batch_refs is not None else self._journal.batches()
        keys = sorted(
            self._journal.keys_in_batches(refs),
            key=lambda item: (item.event_id, item.version),
        )
        stored = self._store.find_versions(keys)
        receipts_processed = 0
        statuses: list[EventStatus] = []
        for key in keys:
            event = self._journal.event(key)
            evidence = self._journal.evidence_for(key)
            cached = self._cache.get(key)
            row = stored.get(key)
            if cached is not None:
                receipts_processed += 1
                evidence.append(
                    "receipt-backed cache confirms "
                    f"v{key.version} at {cached.confirmed_at.isoformat()}"
                )
                statuses.append(
                    EventStatus(
                        event,
                        EventState.PERSISTED,
                        evidence,
                        stored=row,
                        verified_in_store=row is not None,
                        confirmed_by_cache=True,
                    )
                )
                continue
            if row is not None:
                evidence.append(
                    f"business store contains row matching {key.event_id} v{key.version}"
                )
                statuses.append(
                    EventStatus(
                        event,
                        EventState.PERSISTED,
                        evidence,
                        stored=row,
                        verified_in_store=True,
                    )
                )
                continue
            state = self._journal.state(key) or EventState.DELIVERED
            status = EventStatus(event, state, evidence)
            if state is EventState.UNKNOWN:
                status.branches = self._branches_for(key, event, evidence)
            statuses.append(status)
        return RecoveryReport(
            statuses=tuple(statuses),
            batch_refs=refs,
            store_queries=1 if keys else 0,
            receipts_processed=receipts_processed,
        )

    def _branches_for(
        self,
        key: EventKey,
        event: IncomingEvent,
        shared_evidence: Sequence[str],
    ) -> list[RecoveryBranch]:
        newer_action = self._newer_version_action(key)
        completed_actions: list[RecoveryAction] = []
        not_completed_actions = [
            RecoveryAction(
                event=event,
                kind="insert_if_absent",
                reason="the write may never have reached the database",
            )
        ]
        if newer_action is not None:
            completed_actions.append(newer_action)
            not_completed_actions.append(newer_action)
        completed = RecoveryBranch(
            key=key,
            name=BRANCH_WRITE_COMPLETED,
            description=(
                f"the write of {key.event_id} v{key.version} committed but its receipt was "
                "lost, so the row is already present"
            ),
            evidence=(
                *shared_evidence,
                "no store row is visible to this run, so completion cannot be disproven",
            ),
            actions=tuple(completed_actions),
        )
        not_completed = RecoveryBranch(
            key=key,
            name=BRANCH_WRITE_NOT_COMPLETED,
            description=(
                f"the write of {key.event_id} v{key.version} did not commit, so the row must "
                "be inserted before any newer version"
            ),
            evidence=(
                *shared_evidence,
                "neither a receipt nor a matching store row establishes persistence",
            ),
            actions=tuple(not_completed_actions),
        )
        return [completed, not_completed]

    def _newer_version_action(self, unknown_key: EventKey) -> RecoveryAction | None:
        latest: IncomingEvent | None = None
        for key in self._journal.versions_of(unknown_key.event_id):
            if key.version > unknown_key.version:
                latest = self._journal.event(key)
        if latest is None:
            return None
        return RecoveryAction(
            event=latest,
            kind="update_to_version",
            reason=(
                f"move the row forward from v{unknown_key.version} "
                f"to the re-sent newer v{latest.version}"
            ),
            expected_version=unknown_key.version,
        )


class RecoveryPlanner:
    """Builds idempotent write plans from a diagnostic report."""

    def plan(self, report: RecoveryReport) -> RecoveryPlan:
        ambiguous = report.ambiguous()
        if ambiguous:
            raise AmbiguousRecoveryError(
                {status.event.key: (status.branches[0], status.branches[1]) for status in ambiguous}
            )
        return RecoveryPlan(actions=tuple(self._safe_actions(report.statuses)))

    def _safe_actions(self, statuses: Iterable[EventStatus]) -> list[RecoveryAction]:
        by_event: dict[str, list[EventStatus]] = defaultdict(list)
        for status in statuses:
            by_event[status.event.event_id].append(status)
        actions: list[RecoveryAction] = []
        for event_statuses in by_event.values():
            ordered = sorted(event_statuses, key=lambda status: status.event.version)
            target = ordered[-1].event
            persisted_versions = [
                status.event.version for status in ordered if status.state is EventState.PERSISTED
            ]
            if persisted_versions and max(persisted_versions) >= target.version:
                continue
            store_baseline = self._store_visible_baseline(ordered)
            if store_baseline is None:
                actions.append(
                    RecoveryAction(
                        event=target,
                        kind="insert_if_absent",
                        reason="no persisted row is visible for this event",
                    )
                )
            else:
                actions.append(
                    RecoveryAction(
                        event=target,
                        kind="update_to_version",
                        reason=f"advance the persisted row from v{store_baseline.version}",
                        expected_version=store_baseline.version,
                    )
                )
        return actions

    @staticmethod
    def _store_visible_baseline(
        ordered: Sequence[EventStatus],
    ) -> PersistedVersion | None:
        for status in reversed(ordered):
            if status.verified_in_store and status.stored is not None:
                return status.stored
        return None


@dataclass
class RecoveryPlan:
    """Idempotent writes that are safe to apply without ambiguity."""

    actions: tuple[RecoveryAction, ...]
    results: list[WriteOutcome] = field(default_factory=list)

    def apply(
        self,
        store: BusinessStore,
        cache: PersistenceCache,
        journal: RecoveryJournal,
    ) -> None:
        for action in self.actions:
            outcome = self._apply_action(store, action)
            self.results.append(outcome)
            journal.confirm_receipt(action.event.key)
            cache.remember_event(action.event)

    @staticmethod
    def _apply_action(store: BusinessStore, action: RecoveryAction) -> WriteOutcome:
        if action.kind == "insert_if_absent":
            return store.insert_if_absent(action.event)
        if action.expected_version is None:
            raise ConflictingVersionError(
                f"update for {action.event.event_id} v{action.event.version} "
                "does not name a baseline version"
            )
        return store.update_to_version(action.event, action.expected_version)


def apply_branch(
    branch: RecoveryBranch,
    store: BusinessStore,
    cache: PersistenceCache,
    journal: RecoveryJournal,
) -> list[WriteOutcome]:
    """Apply one possible outcome of an ambiguous write.

    Under the "write completed" branch the lost receipt is reconstructed.
    If the database does not actually contain that row, it is inserted
    idempotently first, so a later version update always has its baseline.
    Under the other branch the missing row is inserted first. Every write
    stays conditional and idempotent.
    """
    outcomes: list[WriteOutcome] = []
    if branch.name == BRANCH_WRITE_COMPLETED:
        journal.confirm_receipt(branch.key)
        ambiguous_event = journal.event(branch.key)
        if store.find_versions((branch.key,)).get(branch.key) is None:
            outcomes.append(store.insert_if_absent(ambiguous_event))
        cache.remember_event(ambiguous_event)
    for action in branch.actions:
        outcome = RecoveryPlan._apply_action(store, action)
        outcomes.append(outcome)
        journal.confirm_receipt(action.event.key)
        cache.remember_event(action.event)
    return outcomes
