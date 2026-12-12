import datetime
import unittest

from booking_intake import resolve
from booking_intake.intake import BookingIntake
from booking_intake.legacy import LegacyReceiver
from booking_intake.ledger import Ledger
from booking_intake.resolve import resolve_booking
from booking_intake.scenario import AGREED, BOOKED, REASSIGNED, Upgrade
from booking_intake.scenario import add_request, build_world, _drain_to_schedule
from booking_intake.scenario import seed_erroneous_collection
from booking_intake.store import Store
from booking_intake import tasks


class ResolveTests(unittest.TestCase):
    def test_new_format_uses_stable_id(self):
        resolution = resolve_booking(
            {'format': 'source', 'raw_arg': 'B'},
            {'generation': 1},
            'A', 1, [(1, 'A')])
        self.assertEqual(resolution.state, resolve.READY)
        self.assertEqual(resolution.source_id, 'B')
        self.assertEqual(resolution.reason, 'stable_source_id')

    def test_new_format_ignores_directory(self):
        # Even when the legacy directory of the booking points elsewhere, the
        # stable id is authoritative.
        resolution = resolve_booking(
            {'format': 'source', 'raw_arg': 'B'},
            {'generation': 1},
            'A', 1, [(1, 'A')])
        self.assertEqual(resolution.source_id, 'B')

    def test_legacy_original_meaning(self):
        resolution = resolve_booking(
            {'format': 'legacy', 'raw_arg': 'DIR'},
            {'generation': 1},
            'A', 1, [(1, 'A')])
        self.assertEqual(resolution.state, resolve.READY)
        self.assertEqual(resolution.source_id, 'A')

    def test_legacy_reassigned_without_evidence_pending(self):
        resolution = resolve_booking(
            {'format': 'legacy', 'raw_arg': 'DIR'},
            {'generation': 1},
            'B', 2, [(2, 'B')])
        self.assertEqual(resolution.state, resolve.PENDING)
        self.assertIsNone(resolution.source_id)
        self.assertEqual(resolution.reason,
                         'directory_reassigned_after_booking')

    def test_legacy_reassigned_with_evidence_original_source(self):
        # If the pre-booking binding survives, it corroborates the original
        # meaning -- never the reassigned warehouse.
        resolution = resolve_booking(
            {'format': 'legacy', 'raw_arg': 'DIR'},
            {'generation': 1},
            'B', 2, [(1, 'A'), (2, 'B')])
        self.assertEqual(resolution.state, resolve.READY)
        self.assertEqual(resolution.source_id, 'A')

    def test_legacy_unbound_pending(self):
        resolution = resolve_booking(
            {'format': 'legacy', 'raw_arg': 'DIR'},
            {'generation': 1},
            None, None, [])
        self.assertEqual(resolution.state, resolve.PENDING)
        self.assertEqual(resolution.reason, 'directory_unbound')

    def test_unknown_format_pending(self):
        resolution = resolve_booking(
            {'format': 'weird', 'raw_arg': 'X'},
            {'generation': 1}, 'A', 1, [(1, 'A')])
        self.assertEqual(resolution.state, resolve.PENDING)
        self.assertEqual(resolution.reason, 'unknown_request_format')


class WorldTests(unittest.TestCase):
    def setUp(self):
        self.huey, self.collection = tasks.create_huey('test-intake')
        self.store = build_world(self.collection)

    def test_scheduled_three_tasks(self):
        self.assertEqual(self.huey.scheduled_count(), 3)

    def test_intake_report_splits_processable_and_pending(self):
        upgrade = Upgrade(self.huey, self.store)
        report = upgrade.run_intake()
        self.assertEqual(report['processable_count'], 2)
        self.assertEqual(report['needs_manual_evidence_count'], 1)

        by_booking = {i['booking_no']: i
                      for i in report['processable'] +
                      report['needs_manual_evidence']}
        self.assertEqual(by_booking['BK-1']['source_id'], 'A')
        self.assertEqual(by_booking['BK-1']['status'], 'processable')
        self.assertEqual(by_booking['BK-3']['source_id'], 'B')
        self.assertEqual(by_booking['BK-3']['status'], 'processable')
        self.assertEqual(by_booking['BK-2']['status'],
                         'needs_manual_evidence')
        self.assertIsNone(by_booking['BK-2']['source_id'])

    def test_second_legacy_never_collected_from_reassigned_warehouse(self):
        upgrade = Upgrade(self.huey, self.store)
        upgrade.run_intake()
        self.assertEqual(self.store.received_count('BK-2'), 0)
        self.assertIsNone(self.store.receipt_for('BK-2'))

    def test_order_is_agreed_due_order(self):
        upgrade = Upgrade(self.huey, self.store)
        report = upgrade.run_intake()
        etas = [item['eta'] for item in report['processable']]
        self.assertEqual(etas, sorted(etas))
        # The first collected booking is the earliest agreed due time even
        # though BK-3 was inserted first.
        collected = [e for e in self.store.events()
                     if e['kind'] == 'collected']
        self.assertEqual([e['booking_no'] for e in collected], ['BK-1', 'BK-3'])

    def test_legacy_status_exit_uses_booking_number(self):
        upgrade = Upgrade(self.huey, self.store)
        upgrade.run_intake()
        status = upgrade.status('BK-1')
        self.assertEqual(status['booking_no'], 'BK-1')
        self.assertEqual(status['directory'], 'OLD-A-DIR')
        self.assertEqual(status['eta'], AGREED['BK-1'].isoformat())
        self.assertEqual(status['received'], 1)

        status2 = upgrade.status('BK-2')
        self.assertEqual(status2['directory'], 'OLD-DIR')
        self.assertEqual(status2['eta'], AGREED['BK-2'].isoformat())
        self.assertEqual(status2['received'], 0)

    def test_rollback_then_upgrade_is_idempotent(self):
        upgrade = Upgrade(self.huey, self.store)
        upgrade.run_intake()
        received_before = {no: self.store.received_count(no)
                           for no in ('BK-1', 'BK-2', 'BK-3')}
        # Snapshot the pending task's eta / raw argument before rollback.
        pending = self.store.request_for_booking('BK-2')

        resent = upgrade.rollback_and_resend()
        self.assertEqual(resent, ['T-2'])

        upgrade.run_intake()
        for no, before in received_before.items():
            self.assertEqual(self.store.received_count(no), before)
        self.assertEqual(self.store.received_count('BK-1'), 1)
        self.assertEqual(self.store.received_count('BK-3'), 3)

        after = self.store.request_for_booking('BK-2')
        self.assertEqual(after['eta'], pending['eta'])
        self.assertEqual(after['raw_arg'], pending['raw_arg'])
        self.assertEqual(after['eta'], AGREED['BK-2'].isoformat())

    def test_agreed_order_stable_across_cycles(self):
        upgrade = Upgrade(self.huey, self.store)
        first = upgrade.run_intake()
        first_order = [i['booking_no'] for i in upgrade.intake.last_outcomes]
        upgrade.rollback_and_resend()
        second = upgrade.run_intake()
        second_order = [i['booking_no'] for i in upgrade.intake.last_outcomes]
        self.assertEqual(first_order, second_order)
        # And it is the agreed due order, not insertion order.
        self.assertEqual(first_order, ['BK-1', 'BK-2', 'BK-3'])

    def test_receipt_present_stops_recolllection(self):
        upgrade = Upgrade(self.huey, self.store)
        upgrade.run_intake()
        receipts = {no: self.store.receipt_for(no)
                    for no in ('BK-1', 'BK-2', 'BK-3')}
        upgrade.run_intake()
        self.assertEqual(
            {no: self.store.receipt_for(no) for no in receipts}, receipts)


class PriorErroneousReceiptTests(unittest.TestCase):
    def setUp(self):
        self.huey, self.collection = tasks.create_huey('prior-intake')
        self.store = build_world(self.collection)
        seed_erroneous_collection(self.huey, self.store)

    def test_prior_receipt_is_not_lawful(self):
        self.assertIsNone(self.store.receipt_for('BK-2'))
        self.assertIsNotNone(self.store.any_receipt_for('BK-2'))

    def test_upgrade_does_not_count_prior_wrong_collection(self):
        upgrade = Upgrade(self.huey, self.store)
        upgrade.run_intake()
        self.assertEqual(self.store.received_count('BK-2'), 0)
        self.assertEqual(upgrade.status('BK-2')['received'], 0)

    def test_prior_receipt_does_not_settle_booking(self):
        # The booking has no lawful receipt, so the old receiver re-sends it.
        upgrade = Upgrade(self.huey, self.store)
        upgrade.run_intake()
        self.assertIn('T-2', upgrade.rollback_and_resend())

    def test_evidence_supplied_then_processed_once(self):
        upgrade = Upgrade(self.huey, self.store)
        upgrade.run_intake()
        self.assertEqual(self.store.received_count('BK-2'), 0)

        # A human supplies the missing evidence: what OLD-DIR meant at
        # booking time.
        self.store.bind_directory('OLD-DIR', 'A', BOOKED)
        upgrade.run_intake()
        self.assertEqual(self.store.received_count('BK-2'), 2)
        self.assertEqual(self.store.receipt_for('BK-2')['source_id'], 'A')

        # And it stays at 2 across another pass.
        upgrade.run_intake()
        self.assertEqual(self.store.received_count('BK-2'), 2)


class LegacyReceiverTests(unittest.TestCase):
    def test_status_unknown_booking(self):
        store = Store()
        ledger = Ledger(store)
        self.assertIsNone(LegacyReceiver(store, ledger).status('nope'))

    def test_no_resend_of_settled_booking(self):
        store = Store()
        store.add_booking('B-1', 'x', 'DIR', BOOKED, AGREED['BK-1'])
        store.add_request('R-1', 'B-1', 'legacy', 'DIR', AGREED['BK-1'], 1)
        ledger = Ledger(store)
        ledger.authorize('B-1', 'A', 1)
        self.assertEqual(LegacyReceiver(store, ledger).resend_unsettled(), [])


class EvidenceVariantTests(unittest.TestCase):
    def test_present_evidence_resolves_to_original_source(self):
        huey, collection = tasks.create_huey('evidence-intake')
        store = Store()
        # A directory that was reassigned but retained its earlier binding.
        store.bind_directory('DIR', 'A', BOOKED)
        store.bind_directory('DIR', 'B', REASSIGNED)
        store.add_booking('B-1', 'one', 'DIR', BOOKED, AGREED['BK-1'])
        add_request(collection, store, 'R-1', 'B-1', 'legacy', 'DIR',
                    AGREED['BK-1'], seq=1)
        _drain_to_schedule(collection.huey)

        upgrade = Upgrade(huey, store)
        report = upgrade.run_intake()
        self.assertEqual(report['processable_count'], 1)
        self.assertEqual(report['processable'][0]['source_id'], 'A')

    def test_new_format_booking_without_directory(self):
        huey, collection = tasks.create_huey('source-only')
        store = Store()
        store.add_booking('B-1', 'one', 'UNUSED-DIR', BOOKED, AGREED['BK-1'])
        add_request(collection, store, 'R-1', 'B-1', 'source', 'B',
                    AGREED['BK-1'], seq=1)
        _drain_to_schedule(collection.huey)
        upgrade = Upgrade(huey, store)
        report = upgrade.run_intake()
        self.assertEqual(report['processable'][0]['source_id'], 'B')
        self.assertEqual(report['processable'][0]['reason'],
                         'stable_source_id')


if __name__ == '__main__':
    unittest.main()
