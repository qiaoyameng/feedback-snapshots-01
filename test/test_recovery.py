# Copyright 2026-present MongoDB, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Test the pymongo.recovery package."""

from __future__ import annotations

import os
import tempfile
import unittest

from pymongo.recovery import (
    BRANCH_WRITE_COMPLETED,
    BRANCH_WRITE_NOT_COMPLETED,
    AmbiguousRecoveryError,
    Archive,
    ConflictingVersionError,
    DuplicateEventConflict,
    EventKey,
    EventState,
    IncomingEvent,
    InMemoryBusinessStore,
    PersistenceCache,
    RecoveryCoordinator,
    RecoveryDiagnostics,
    RecoveryJournal,
    RecoveryPlanner,
    WriteOutcome,
    apply_branch,
)
from pymongo.recovery.store import MongoBusinessStore


def event(
    event_id: str,
    version: int,
    cursor_id: int = 7,
    batch_index: int = 0,
    observed_state: EventState = EventState.DELIVERED,
    payload: dict | None = None,
) -> IncomingEvent:
    return IncomingEvent(
        event_id=event_id,
        version=version,
        payload=payload if payload is not None else {"value": version},
        cursor_id=cursor_id,
        batch_index=batch_index,
        observed_state=observed_state,
    )


class TestModel(unittest.TestCase):
    def test_event_key_validation(self) -> None:
        with self.assertRaises(ValueError):
            EventKey("", 1)
        with self.assertRaises(ValueError):
            EventKey("x", 0)

    def test_incoming_event_validation(self) -> None:
        with self.assertRaises(ValueError):
            IncomingEvent("x", 1, {}, 7, 0, EventState.PERSISTED)
        with self.assertRaises(ValueError):
            IncomingEvent("x", 1, {}, -1, 0)
        with self.assertRaises(ValueError):
            IncomingEvent("x", 1, {}, 7, -1)

    def test_lifecycle_cannot_move_backwards(self) -> None:
        journal = RecoveryJournal()
        journal.record_delivery(event("x", 1, observed_state=EventState.CONSUMED))
        journal.mark_write_attempted(EventKey("x", 1))
        journal.confirm_receipt(EventKey("x", 1))
        with self.assertRaises(ValueError):
            journal.mark_consumed(EventKey("x", 1))


class TestJournal(unittest.TestCase):
    def test_redelivery_of_identical_event_is_idempotent(self) -> None:
        journal = RecoveryJournal()
        first = journal.record_delivery(event("C", 1))
        second = journal.record_delivery(event("C", 1, batch_index=1))
        self.assertIs(first, second)
        self.assertEqual(journal.keys(), (EventKey("C", 1),))
        self.assertEqual(journal.keys_in_batch(7, 1), (EventKey("C", 1),))

    def test_redelivery_with_changed_payload_is_conflict(self) -> None:
        journal = RecoveryJournal()
        journal.record_delivery(event("C", 1, payload={"value": 1}))
        with self.assertRaises(DuplicateEventConflict):
            journal.record_delivery(event("C", 1, batch_index=1, payload={"value": 9}))

    def test_unknown_transition_requires_delivery(self) -> None:
        journal = RecoveryJournal()
        with self.assertRaises(KeyError):
            journal.mark_write_attempted(EventKey("ghost", 1))

    def test_batch_indexing_and_scoping(self) -> None:
        journal = RecoveryJournal()
        journal.record_delivery(event("A", 1, batch_index=0))
        journal.record_delivery(event("B", 1, batch_index=0))
        journal.record_delivery(event("B", 2, batch_index=1))
        self.assertEqual(journal.batches(), ((7, 0), (7, 1)))
        self.assertEqual(
            set(journal.keys_in_batch(7, 0)),
            {EventKey("A", 1), EventKey("B", 1)},
        )
        self.assertEqual(journal.keys_in_batches([(7, 1)]), (EventKey("B", 2),))

    def test_snapshot_and_evidence_keep_original_facts(self) -> None:
        journal = RecoveryJournal()
        journal.record_delivery(event("A", 1, observed_state=EventState.CONSUMED))
        journal.mark_write_attempted(EventKey("A", 1))
        snapshot = journal.snapshot()
        states = [entry["state"] for entry in snapshot["entries"]]
        self.assertEqual(states, ["delivered", "consumed", "unknown"])
        evidence = journal.evidence_for(EventKey("A", 1))
        self.assertEqual(len(evidence), 3)
        self.assertIn("write receipt lost", evidence[-1])


class TestPersistenceCache(unittest.TestCase):
    def test_cache_only_knows_confirmed_versions(self) -> None:
        cache = PersistenceCache()
        journal = RecoveryJournal()
        journal.record_delivery(event("A", 1))
        self.assertFalse(cache.is_persisted(EventKey("A", 1)))
        cache.remember_event(journal.event(EventKey("A", 1)))
        self.assertTrue(cache.is_persisted(EventKey("A", 1)))
        self.assertEqual(cache.latest("A").version, 1)
        self.assertIsNone(cache.latest("missing"))


class TestInMemoryBusinessStore(unittest.TestCase):
    def setUp(self) -> None:
        self.store = InMemoryBusinessStore()

    def test_insert_then_idempotent_reinsert(self) -> None:
        self.assertEqual(self.store.insert_if_absent(event("A", 1)), WriteOutcome.APPLIED)
        self.assertEqual(self.store.insert_if_absent(event("A", 1)), WriteOutcome.ALREADY_PRESENT)

    def test_update_requires_baseline_row(self) -> None:
        with self.assertRaises(ConflictingVersionError):
            self.store.update_to_version(event("B", 2), expected_version=1)

    def test_update_advances_only_from_expected_version(self) -> None:
        self.store.insert_if_absent(event("B", 1))
        self.assertEqual(
            self.store.update_to_version(event("B", 2), expected_version=1),
            WriteOutcome.APPLIED,
        )
        self.assertEqual(self.store.stored("B").version, 2)
        self.assertEqual(
            self.store.update_to_version(event("B", 2), expected_version=1),
            WriteOutcome.ALREADY_PRESENT,
        )

    def test_same_version_payload_change_is_conflict(self) -> None:
        self.store.insert_if_absent(event("B", 1, payload={"value": 1}))
        with self.assertRaises(ConflictingVersionError):
            self.store.insert_if_absent(event("B", 1, payload={"value": 2}))

    def test_find_versions_is_one_batched_query(self) -> None:
        self.store.insert_if_absent(event("A", 1))
        self.store.insert_if_absent(event("B", 1))
        before = self.store.query_count
        found = self.store.find_versions([EventKey("A", 1), EventKey("B", 1), EventKey("C", 1)])
        self.assertEqual(set(found), {EventKey("A", 1), EventKey("B", 1)})
        self.assertEqual(self.store.query_count, before + 1)
        self.assertEqual(self.store.find_versions([]), {})
        self.assertEqual(self.store.query_count, before + 1)


class TestDiagnostics(unittest.TestCase):
    def build_interrupted_sync(self) -> RecoveryCoordinator:
        coordinator = RecoveryCoordinator(
            RecoveryJournal(), PersistenceCache(), InMemoryBusinessStore()
        )
        coordinator.deliver(event("A", 1, batch_index=0, observed_state=EventState.CONSUMED))
        coordinator.deliver(event("B", 1, batch_index=0, observed_state=EventState.CONSUMED))
        coordinator.deliver(event("C", 1, batch_index=0))
        coordinator.confirm_receipt(EventKey("A", 1))
        coordinator._store.insert_if_absent(coordinator._journal.event(EventKey("A", 1)))
        coordinator.mark_write_attempted(EventKey("B", 1))
        coordinator.deliver(event("B", 2, batch_index=1, observed_state=EventState.CONSUMED))
        coordinator.deliver(event("C", 1, batch_index=1))
        return coordinator

    def test_four_states_are_distinguished(self) -> None:
        coordinator = self.build_interrupted_sync()
        report = coordinator.diagnose()
        by_id = {
            (status.event.event_id, status.event.version): status for status in report.statuses
        }
        self.assertEqual(by_id[("A", 1)].state, EventState.PERSISTED)
        self.assertEqual(by_id[("B", 1)].state, EventState.UNKNOWN)
        self.assertEqual(by_id[("B", 2)].state, EventState.CONSUMED)
        self.assertEqual(by_id[("C", 1)].state, EventState.DELIVERED)

    def test_unknown_write_offers_two_evidence_backed_branches(self) -> None:
        coordinator = self.build_interrupted_sync()
        report = coordinator.diagnose()
        b_status = next(
            status for status in report.statuses if status.event.key == EventKey("B", 1)
        )
        names = [branch.name for branch in b_status.branches]
        self.assertEqual(names, [BRANCH_WRITE_COMPLETED, BRANCH_WRITE_NOT_COMPLETED])
        completed, not_completed = b_status.branches
        self.assertEqual([action.kind for action in completed.actions], ["update_to_version"])
        self.assertEqual(
            [action.kind for action in not_completed.actions],
            ["insert_if_absent", "update_to_version"],
        )
        for branch in b_status.branches:
            self.assertTrue(branch.evidence)
            self.assertEqual(branch.key, EventKey("B", 1))

    def test_unknown_write_without_newer_version(self) -> None:
        journal = RecoveryJournal()
        cache = PersistenceCache()
        store = InMemoryBusinessStore()
        journal.record_delivery(event("B", 1, observed_state=EventState.CONSUMED))
        journal.mark_write_attempted(EventKey("B", 1))
        report = RecoveryDiagnostics(journal, cache, store).diagnose()
        branches = report.ambiguous()[0].branches
        self.assertEqual(branches[0].actions, ())
        self.assertEqual([action.kind for action in branches[1].actions], ["insert_if_absent"])

    def test_store_row_alone_proves_persistence(self) -> None:
        journal = RecoveryJournal()
        cache = PersistenceCache()
        store = InMemoryBusinessStore()
        journal.record_delivery(event("A", 1))
        store.insert_if_absent(event("A", 1))
        report = RecoveryDiagnostics(journal, cache, store).diagnose()
        self.assertEqual(report.statuses[0].state, EventState.PERSISTED)

    def test_diagnostic_cost_scopes_to_involved_batches(self) -> None:
        coordinator = self.build_interrupted_sync()
        store = coordinator._store  # type: ignore[attr-defined]
        store.insert_if_absent(event("UNRELATED", 9))
        report = coordinator.diagnose()
        self.assertEqual(report.store_queries, 1)
        self.assertEqual(report.receipts_processed, 1)
        self.assertEqual(report.batch_refs, ((7, 0), (7, 1)))
        self.assertNotIn(
            "UNRELATED",
            {status.event.event_id for status in report.statuses},
        )
        scoped = coordinator.diagnose(batch_refs=[(7, 0)])
        self.assertEqual(
            {status.event.key for status in scoped.statuses},
            {EventKey("A", 1), EventKey("B", 1), EventKey("C", 1)},
        )
        self.assertEqual(scoped.store_queries, 1)

    def test_many_batches_still_one_store_query(self) -> None:
        journal = RecoveryJournal()
        store = InMemoryBusinessStore()
        for batch in range(20):
            journal.record_delivery(event(f"E{batch}", 1, batch_index=batch))
        report = RecoveryDiagnostics(journal, PersistenceCache(), store).diagnose()
        self.assertEqual(report.store_queries, 1)
        self.assertEqual(len(report.statuses), 20)


class TestPlanner(unittest.TestCase):
    def test_plan_refused_while_ambiguous(self) -> None:
        coordinator = RecoveryCoordinator(
            RecoveryJournal(), PersistenceCache(), InMemoryBusinessStore()
        )
        coordinator.deliver(event("B", 1, observed_state=EventState.CONSUMED))
        coordinator.mark_write_attempted(EventKey("B", 1))
        report = coordinator.diagnose()
        with self.assertRaises(AmbiguousRecoveryError):
            RecoveryPlanner().plan(report)

    def test_plan_only_inserts_or_advances(self) -> None:
        journal = RecoveryJournal()
        cache = PersistenceCache()
        store = InMemoryBusinessStore()
        journal.record_delivery(event("A", 1, observed_state=EventState.CONSUMED))
        journal.confirm_receipt(EventKey("A", 1))
        cache.remember_event(journal.event(EventKey("A", 1)))
        store.insert_if_absent(journal.event(EventKey("A", 1)))
        journal.record_delivery(event("C", 1))
        report = RecoveryDiagnostics(journal, cache, store).diagnose()
        plan = RecoveryPlanner().plan(report)
        self.assertEqual(
            [(action.event.event_id, action.kind) for action in plan.actions],
            [("C", "insert_if_absent")],
        )
        plan.apply(store, cache, journal)
        second = RecoveryPlanner().plan(RecoveryDiagnostics(journal, cache, store).diagnose())
        self.assertEqual(second.actions, ())


class TestCoordinator(unittest.TestCase):
    def build_interrupted_sync(self) -> RecoveryCoordinator:
        coordinator = RecoveryCoordinator(
            RecoveryJournal(), PersistenceCache(), InMemoryBusinessStore()
        )
        coordinator.deliver(event("A", 1, observed_state=EventState.CONSUMED))
        coordinator.deliver(event("B", 1, observed_state=EventState.CONSUMED))
        coordinator.deliver(event("C", 1))
        coordinator.confirm_receipt(EventKey("A", 1))
        coordinator._store.insert_if_absent(coordinator._journal.event(EventKey("A", 1)))
        coordinator.mark_write_attempted(EventKey("B", 1))
        coordinator.deliver(event("B", 2, observed_state=EventState.CONSUMED))
        coordinator.deliver(event("C", 1, batch_index=1))
        return coordinator

    def test_recover_refuses_without_branch_choice(self) -> None:
        coordinator = self.build_interrupted_sync()
        store = coordinator._store  # type: ignore[attr-defined]
        writes_before = store.write_count
        with self.assertRaises(AmbiguousRecoveryError):
            coordinator.recover()
        self.assertEqual(store.write_count, writes_before)

    def test_one_missing_choice_blocks_all_writes(self) -> None:
        coordinator = RecoveryCoordinator(
            RecoveryJournal(), PersistenceCache(), InMemoryBusinessStore()
        )
        for event_id in ("B", "D"):
            coordinator.deliver(event(event_id, 1, observed_state=EventState.CONSUMED))
            coordinator.mark_write_attempted(EventKey(event_id, 1))
        store = coordinator._store  # type: ignore[attr-defined]
        with self.assertRaises(AmbiguousRecoveryError):
            coordinator.recover({EventKey("B", 1): BRANCH_WRITE_COMPLETED})
        self.assertEqual(store.write_count, 0)

    def test_backfilled_receipt_confirms_completed_branch(self) -> None:
        coordinator = self.build_interrupted_sync()
        report, confirmed = coordinator.backfill_receipt(EventKey("B", 1))
        self.assertEqual(confirmed, BRANCH_WRITE_COMPLETED)
        self.assertEqual(report.ambiguous(), ())
        result = coordinator.recover()
        store = coordinator._store  # type: ignore[attr-defined]
        self.assertEqual(store.stored("A").version, 1)
        self.assertEqual(store.stored("B").version, 2)
        self.assertEqual(store.stored("C").version, 1)
        self.assertEqual(
            [action.event.event_id for action in result.plan.actions],
            ["B", "C"],
        )

    def test_both_branches_converge_on_the_same_final_rows(self) -> None:
        for choice in (BRANCH_WRITE_COMPLETED, BRANCH_WRITE_NOT_COMPLETED):
            coordinator = self.build_interrupted_sync()
            store = coordinator._store  # type: ignore[attr-defined]
            result = coordinator.recover({EventKey("B", 1): choice})
            self.assertEqual(
                (store.stored("B").version, store.stored("B").payload),
                (2, {"value": 2}),
            )
            self.assertEqual(store.stored("C").version, 1)
            self.assertTrue(
                all(status.state is EventState.PERSISTED for status in result.final_report.statuses)
            )

    def test_recovery_is_idempotent(self) -> None:
        coordinator = self.build_interrupted_sync()
        coordinator.recover({EventKey("B", 1): BRANCH_WRITE_COMPLETED})
        store = coordinator._store  # type: ignore[attr-defined]
        writes_after_first = store.write_count
        coordinator.recover()
        self.assertEqual(store.write_count, writes_after_first)

    def test_archive_preserves_original_and_recovered_facts(self) -> None:
        coordinator = self.build_interrupted_sync()
        result = coordinator.recover({EventKey("B", 1): BRANCH_WRITE_NOT_COMPLETED})
        archive = result.original_archive
        b_facts = archive.event_facts("B")
        self.assertIn("unknown", [fact["state"] for fact in b_facts])
        payload = archive.to_dict()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "archive.json")
            archive.save(path)
            reloaded = Archive.load(path)
        self.assertEqual(reloaded.to_dict(), payload)
        final = {
            (status.event.event_id, status.event.version): status.state
            for status in result.final_report.statuses
        }
        self.assertTrue(all(state is EventState.PERSISTED for state in final.values()))

    def test_apply_branch_directly(self) -> None:
        journal = RecoveryJournal()
        cache = PersistenceCache()
        store = InMemoryBusinessStore()
        journal.record_delivery(event("B", 1, observed_state=EventState.CONSUMED))
        journal.mark_write_attempted(EventKey("B", 1))
        report = RecoveryDiagnostics(journal, cache, store).diagnose()
        branch = report.ambiguous()[0].branches[1]
        outcomes = apply_branch(branch, store, cache, journal)
        self.assertEqual(outcomes, [WriteOutcome.APPLIED])
        self.assertEqual(store.stored("B").version, 1)
        self.assertEqual(journal.state(EventKey("B", 1)), EventState.PERSISTED)


class FakeUpdateResult:
    def __init__(self, modified_count: int = 0, upserted_id: object = None) -> None:
        self.modified_count = modified_count
        self.upserted_id = upserted_id


class FakeCollection:
    """Minimal collection surface used by MongoBusinessStore."""

    def __init__(self) -> None:
        self.docs: dict[str, dict] = {}

    def find(self, query: dict, projection: dict) -> list[dict]:
        ids = query["event_id"]["$in"]
        return [dict(self.docs[event_id]) for event_id in ids if event_id in self.docs]

    def find_one(self, query: dict, projection: dict) -> dict | None:
        doc = self.docs.get(query["event_id"])
        return dict(doc) if doc is not None else None

    def update_one(self, query: dict, update: dict, upsert: bool = False) -> FakeUpdateResult:
        event_id = query["event_id"]
        if "$setOnInsert" in update:
            if event_id in self.docs:
                return FakeUpdateResult()
            self.docs[event_id] = dict(update["$setOnInsert"])
            return FakeUpdateResult(upserted_id=event_id)
        expected_version = query["version"]
        existing = self.docs.get(event_id)
        if existing is None or existing["version"] != expected_version:
            return FakeUpdateResult()
        self.docs[event_id] = dict(update["$set"])
        return FakeUpdateResult(modified_count=1)


class TestMongoBusinessStore(unittest.TestCase):
    def setUp(self) -> None:
        self.store = MongoBusinessStore(FakeCollection())

    def test_conditional_insert_and_update(self) -> None:
        first = event("B", 1)
        self.assertEqual(self.store.insert_if_absent(first), WriteOutcome.APPLIED)
        self.assertEqual(self.store.insert_if_absent(first), WriteOutcome.ALREADY_PRESENT)
        self.assertEqual(
            self.store.update_to_version(event("B", 2), expected_version=1),
            WriteOutcome.APPLIED,
        )
        found = self.store.find_versions([EventKey("B", 2)])
        self.assertEqual(found[EventKey("B", 2)].payload, {"value": 2})

    def test_update_without_baseline_raises(self) -> None:
        with self.assertRaises(ConflictingVersionError):
            self.store.update_to_version(event("B", 2), expected_version=1)

    def test_same_version_payload_change_raises(self) -> None:
        self.store.insert_if_absent(event("B", 1, payload={"value": 1}))
        with self.assertRaises(ConflictingVersionError):
            self.store.insert_if_absent(event("B", 1, payload={"value": 2}))


if __name__ == "__main__":
    unittest.main()
