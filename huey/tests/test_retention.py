import json
import unittest

from huey import MemoryHuey
from huey.contrib import retention as R
from huey.tests.base import BaseTestCase


def task_name(wrapper):
    cls = wrapper.task_class
    return '%s.%s' % (cls.__module__, cls.__name__)


class RetentionTestCase(BaseTestCase):
    def setUp(self):
        super(RetentionTestCase, self).setUp()

        @self.huey.task()
        def generate_report(n):
            return 'report-%s' % n

        @self.huey.task()
        def appointment(result_id):
            return 'appointment:%s' % result_id

        self.generate_report = generate_report
        self.appointment = appointment
        self.report_task = task_name(generate_report)

    def get_huey(self):
        return MemoryHuey('retention', utc=False)

    def run_task(self, result):
        task = self.huey.dequeue()
        self.assertTrue(task is not None)
        self.huey.execute(task)

    def schedule(self, result_id):
        res = self.appointment.schedule((result_id,), delay=3600)
        # Move the enqueued task into the schedule.
        self.huey.execute(self.huey.dequeue())
        self.assertEqual(self.huey.scheduled_count(), 1)
        return res

    def consumed_report(self, n=1):
        result = self.generate_report(n)
        self.run_task(result)
        value = result.get()             # destructive default read
        self.assertFalse(self.huey.storage.has_data_for_key(result.id))
        R.record_input(self.huey, result.id, self.report_task,
                       args=(n,), kwargs={}, report_key='report:first')
        R.record_report(self.huey, 'first', self.report_task, args=(n,),
                        kwargs={}, result=value)
        return result, value

    def backend_item(self, n, scheduled=False):
        result = self.generate_report(n)
        self.run_task(result)
        self.assertTrue(self.huey.storage.has_data_for_key(result.id))
        R.record_input(self.huey, result.id, self.report_task,
                       args=(n,), kwargs={})
        res = self.schedule(result.id) if scheduled else None
        return result, res

    def unreferenced_item(self, n):
        result = self.generate_report(n)
        self.run_task(result)
        self.assertTrue(self.huey.storage.has_data_for_key(result.id))
        R.record_input(self.huey, result.id, self.report_task,
                       args=(n,), kwargs={})
        return result


class TestRetentionScenario(RetentionTestCase):
    def test_three_items(self):
        first, value = self.consumed_report()
        second, scheduled = self.backend_item(2, scheduled=True)
        third = self.unreferenced_item(3)

        audit = R.audit(self.huey)
        by_key = {item['key']: item for item in audit}

        # First item: already consumed but a readable copy + input exist.
        self.assertEqual(by_key[first.id]['decision'], R.ALREADY_GONE)
        self.assertTrue(by_key[first.id]['reopenable'])

        # Second item: retained because the scheduled task takes its id.
        self.assertEqual(by_key[second.id]['decision'], R.RETAIN)
        self.assertEqual(by_key[second.id]['reason'], R.RETAIN_SCHEDULED)
        self.assertEqual(by_key[second.id]['dependent_task_id'],
                         scheduled.id)

        # Third item: releasable.
        self.assertEqual(by_key[third.id]['decision'], R.RELEASE)

        receipt = R.apply(self.huey, audit, receipt_id='rcpt-1')
        self.assertEqual(receipt['released'], [third.id])
        self.assertTrue(self.huey.storage.has_data_for_key(second.id))
        self.assertFalse(self.huey.storage.has_data_for_key(third.id))
        self.assertNotIn(third.id, self.huey.all_results())

        # The receipt survives in storage and still names the withheld item.
        stored = R.load_receipt(self.huey, 'rcpt-1')
        self.assertEqual(stored['released'], [third.id])
        withheld = [item for item in stored['items']
                    if item['key'] == second.id]
        self.assertEqual(withheld[0]['outcome'], R.RETAIN)
        self.assertEqual(withheld[0]['reason'], R.RETAIN_SCHEDULED)
        self.assertEqual(stored['scheduled'][0]['task_id'], scheduled.id)
        self.assertEqual(stored['scheduled'][0]['args'], (second.id,))

    def test_audit_is_read_only(self):
        first, _ = self.consumed_report()
        second, _ = self.backend_item(2, scheduled=True)
        third = self.unreferenced_item(3)
        before = self.huey.storage.result_items()

        audit = R.audit(self.huey)
        audited = {item['key'] for item in audit}
        self.assertTrue(set(before).issubset(audited))
        self.assertEqual(self.huey.storage.result_items(), before)
        self.assertTrue(self.huey.storage.has_data_for_key(third.id))

        # inspect() must not consume either.
        observed = R.inspect(self.huey, [third.id, 'absent'])
        self.assertEqual(observed[0]['state'], 'readable')
        self.assertEqual(observed[1]['state'], 'missing')
        self.assertTrue(self.huey.storage.has_data_for_key(third.id))

    def test_scheduled_task_still_reads_second_item(self):
        second, scheduled = self.backend_item(2, scheduled=True)
        third = self.unreferenced_item(3)
        R.apply(self.huey, R.audit(self.huey), receipt_id='rcpt')

        (task,) = self.huey.scheduled()
        self.assertEqual(task.id, scheduled.id)
        self.assertEqual(task.args, (second.id,))
        data = self.huey.storage.peek_data(second.id)
        self.assertNotEqual(data, None)
        self.assertEqual(self.huey.serializer.deserialize(bytes(data)),
                         'report-2')

    def test_third_item_disappears_from_storage_queries(self):
        third = self.unreferenced_item(3)
        R.apply(self.huey, R.audit(self.huey), receipt_id='rcpt')
        self.assertNotIn(third.id, self.huey.all_results())
        self.assertFalse(self.huey.storage.has_data_for_key(third.id))
        # Only the recorded input and the receipt remain; the released result
        # body is gone from every result-store query.
        remaining = set(self.huey.all_results())
        self.assertFalse(any(key == third.id for key in remaining))
        self.assertTrue(all(key.startswith((R.META_PREFIX, R.REPORT_PREFIX))
                            for key in remaining))


class TestRollbackAndReservation(RetentionTestCase):
    def test_cancelled_reservation_input_is_kept_for_restore(self):
        # The result is referenced by a scheduled task.  If cleanup only
        # looked at the live schedule at commit time, a reservation that was
        # temporarily cancelled would let the input be deleted, and restoring
        # the reservation would then find nothing.  Apply must keep it.
        second, scheduled = self.backend_item(2, scheduled=True)
        third = self.unreferenced_item(3)
        audit = R.audit(self.huey)

        scheduled.revoke()  # cancelled
        receipt = R.apply(self.huey, audit, receipt_id='rcpt')
        self.assertEqual(receipt['released'], [third.id])
        self.assertTrue(self.huey.storage.has_data_for_key(second.id))

        scheduled.restore()  # reservation comes back
        self.assertEqual(self.huey.scheduled_count(), 1)
        (task,) = self.huey.scheduled()
        self.assertEqual(task.args, (second.id,))
        self.assertEqual(
            self.huey.serializer.deserialize(
                bytes(self.huey.storage.peek_data(second.id))),
            'report-2')

    def test_restore_during_apply_keeps_receipt_evidence(self):
        second, scheduled = self.backend_item(2, scheduled=True)
        third = self.unreferenced_item(3)
        audit = R.audit(self.huey)

        real_scan = R._scan_store
        calls = []

        def scan(huey):
            result = real_scan(huey)
            calls.append(1)
            if len(calls) == 2:
                scheduled.restore()
            return result

        scheduled.revoke()
        R._scan_store = scan
        try:
            receipt = R.apply(self.huey, audit, receipt_id='rcpt')
        finally:
            R._scan_store = real_scan

        self.assertEqual(receipt['released'], [third.id])
        withheld = [e for e in receipt['items']
                    if e['key'] == second.id][0]
        self.assertEqual(withheld['outcome'], R.RETAIN)
        self.assertEqual(withheld['reason'], R.RETAIN_SCHEDULED)
        self.assertEqual(withheld['dependent_task_id'], scheduled.id)
        self.assertTrue(self.huey.storage.has_data_for_key(second.id))

    def test_rollback_restores_and_reaudits(self):
        second, _ = self.backend_item(2, scheduled=True)
        third = self.unreferenced_item(3)
        receipt = R.apply(self.huey, R.audit(self.huey), receipt_id='rcpt')
        self.assertEqual(receipt['released'], [third.id])

        rolled = R.rollback(self.huey, 'rcpt')
        self.assertEqual(rolled['rollback']['restored'], [third.id])
        self.assertTrue(self.huey.storage.has_data_for_key(third.id))
        self.assertEqual(rolled['rollback']['unrestorable'], [])
        self.assertEqual(rolled['rollback']['cannot_release'], [])

        # Once restored, the result is releasable again unless an operator
        # passes the receipt's keep-set.
        kept = R.audit(self.huey, keep=rolled['rollback']['restored'])
        by_key = {item['key']: item for item in kept}
        self.assertEqual(by_key[third.id]['decision'], R.RETAIN)
        self.assertEqual(by_key[third.id]['reason'],
                         'kept by rollback receipt')

    def test_rollback_reports_unrestorable(self):
        third = self.unreferenced_item(3)
        R.apply(self.huey, R.audit(self.huey), receipt_id='rcpt')
        receipt = R.load_receipt(self.huey, 'rcpt')
        quarantine = receipt['quarantine'][third.id]
        self.huey.delete(quarantine)

        rolled = R.rollback(self.huey, 'rcpt')
        self.assertEqual(rolled['rollback']['restored'], [])
        self.assertEqual(rolled['rollback']['unrestorable'][0]['key'],
                         third.id)
        self.assertEqual(rolled['rollback']['unrestorable'][0]['reason'],
                         'quarantine missing')


class TestReopenAndMissingInput(RetentionTestCase):
    def test_reopen_consumed_report_from_input(self):
        first, value = self.consumed_report()
        out = R.reopen(self.huey, first.id)
        self.assertEqual(out['value'], value)
        self.assertTrue(out['matches_report'])
        self.assertEqual(out['input']['task'], self.report_task)
        self.assertEqual(out['input']['args'], (1,))
        self.assertTrue(self.huey.storage.has_data_for_key(first.id))

    def test_reopen_after_cleanup_uses_receipt_input(self):
        first, value = self.consumed_report()
        third = self.unreferenced_item(3)
        receipt = R.apply(self.huey, R.audit(self.huey), receipt_id='rcpt')
        self.assertEqual(receipt['released'], [third.id])

        # Remove the standalone input metadata to force receipt lookup.
        self.huey.delete(R.INPUT_PREFIX + first.id)
        out = R.reopen(self.huey, first.id, receipt=receipt)
        self.assertEqual(out['value'], value)

    def test_reopen_report_refreshes_copy(self):
        first, value = self.consumed_report()
        out = R.reopen_report(self.huey, 'first')
        self.assertEqual(out['value'], value)
        self.assertTrue(out['matches_previous'])

    def test_missing_input_is_reported_with_actual_read(self):
        audit = R.audit(self.huey, report_keys=['report:gone'])
        item = [i for i in audit if i['key'] == 'report:gone'][0]
        self.assertEqual(item['decision'], R.MISSING_INPUT)
        self.assertTrue(item['missing_input'])
        self.assertEqual(item['observed']['state'], 'missing')

        with self.assertRaises(R.ReportUnavailable) as ctx:
            R.reopen(self.huey, 'report:gone')
        self.assertEqual(ctx.exception.observed['state'], 'missing')
        self.assertEqual(ctx.exception.observed['error_type'], 'EmptyData')

        # A missing-input entry is never released.
        receipt = R.apply(self.huey, audit, receipt_id='rcpt')
        self.assertNotIn('report:gone', receipt['released'])

    def test_unreadable_copy_reports_error(self):
        self.huey.storage.put_data('report:bad', b'not-a-pickle')
        audit = R.audit(self.huey)
        item = [i for i in audit if i['key'] == 'report:bad'][0]
        self.assertEqual(item['decision'], R.MISSING_INPUT)
        self.assertEqual(item['observed']['state'], 'unreadable')
        self.assertEqual(item['observed']['error_type'], 'UnpicklingError')


class TestClassification(RetentionTestCase):
    def test_opaque_keys_never_released(self):
        self.huey.put('r:abc', (None, True))
        self.huey.put('app.task.rt', (None, False))
        self.huey.put('app.lock.thing', '1')
        audit = R.audit(self.huey)
        for item in audit:
            if item['key'] in ('r:abc', 'app.task.rt', 'app.lock.thing'):
                self.assertEqual(item['decision'], R.RETAIN)
                self.assertEqual(item['reason'], R.RETAIN_OPAQUE)
        receipt = R.apply(self.huey, audit, receipt_id='rcpt')
        self.assertEqual(receipt['released'], [])

    def test_declared_reference_retains(self):
        third = self.unreferenced_item(3)
        audit = R.audit(self.huey, references={third.id: ['job-1']})
        item = [i for i in audit if i['key'] == third.id][0]
        self.assertEqual(item['decision'], R.RETAIN)
        self.assertEqual(item['reason'], R.RETAIN_SCHEDULED)
        self.assertEqual(item['dependent_task_id'], 'job-1')

    def test_changed_value_is_not_deleted(self):
        third = self.unreferenced_item(3)
        audit = R.audit(self.huey)
        self.huey.storage.put_data(third.id, b'changed')
        receipt = R.apply(self.huey, audit, receipt_id='rcpt')
        self.assertEqual(receipt['released'], [])
        self.assertEqual(receipt['summary'][R.RETAIN_CHANGED], 1)

    def test_guard_defers_release(self):
        third = self.unreferenced_item(3)
        audit = R.audit(self.huey)
        receipt = R.apply(self.huey, audit, receipt_id='rcpt',
                          guard=lambda: True)
        self.assertEqual(receipt['released'], [])
        self.assertEqual(receipt['summary'][R.RETAIN_GUARD], 1)
        self.assertTrue(self.huey.storage.has_data_for_key(third.id))

    def test_protected_keys_cannot_be_released_by_edited_audit(self):
        third = self.unreferenced_item(3)
        audit = R.audit(self.huey)
        for item in audit.items:
            item['decision'] = R.RELEASE
        receipt = R.apply(self.huey, audit, receipt_id='rcpt')
        self.assertEqual(receipt['released'], [third.id])
        remaining = dict(self.huey.storage.result_items())
        self.assertTrue(all(key.startswith((R.META_PREFIX, R.REPORT_PREFIX))
                            for key in remaining))
        self.assertTrue(any(key.startswith(R.INPUT_PREFIX)
                            for key in remaining))


class TestReceiptStorage(RetentionTestCase):
    def test_receipts_are_listed_and_not_released(self):
        third = self.unreferenced_item(3)
        R.apply(self.huey, R.audit(self.huey), receipt_id='a')
        R.apply(self.huey, R.audit(self.huey), receipt_id='b')
        receipts = R.list_receipts(self.huey)
        self.assertEqual(sorted(receipts), ['a', 'b'])

        audit = R.audit(self.huey)
        for item in audit:
            if item['key'].startswith(R.RECEIPT_PREFIX):
                self.assertEqual(item['decision'], R.RETAIN)
                self.assertEqual(item['reason'], R.RETAIN_METADATA)

    def test_receipt_json_roundtrip(self):
        third = self.unreferenced_item(3)
        receipt = R.apply(self.huey, R.audit(self.huey), receipt_id='rcpt')
        text = R.receipt_to_json(receipt)
        restored = json.loads(text)
        self.assertEqual(restored['receipt_id'], 'rcpt')
        self.assertEqual(restored['released'], [third.id])

    def test_verify_reopens_and_checks_scheduled(self):
        first, value = self.consumed_report()
        second, scheduled = self.backend_item(2, scheduled=True)
        third = self.unreferenced_item(3)
        R.apply(self.huey, R.audit(self.huey), receipt_id='rcpt')

        evidence = R.verify(self.huey, 'rcpt')
        self.assertEqual(evidence['receipt_id'], 'rcpt')
        reopened = [r for r in evidence['reopened'] if r['key'] == first.id]
        self.assertEqual(reopened[0]['value'], value)
        self.assertEqual(reopened[0]['input']['args'], (1,))

        scheduled_evidence = evidence['scheduled_results'][0]
        self.assertEqual(scheduled_evidence['task_id'], scheduled.id)
        self.assertEqual(scheduled_evidence['results'][0]['key'], second.id)
        self.assertEqual(scheduled_evidence['results'][0]['state'],
                         'readable')
        self.assertIn('report-2',
                      scheduled_evidence['results'][0]['value_repr'])

        retention = {r['key']: r for r in evidence['retention']}
        self.assertEqual(retention[second.id]['reason'],
                         R.RETAIN_SCHEDULED)
        self.assertEqual(retention[third.id]['outcome'], R.RELEASE)
        # verify() must not consume the scheduled task's result.
        self.assertTrue(self.huey.storage.has_data_for_key(second.id))


class TestCatalog(RetentionTestCase):
    class Catalog(object):
        def __init__(self, specs):
            self.specs = specs
        def keys(self):
            return self.specs
        def input_for(self, key):
            return self.specs.get(key, {}).get('input')
        def is_report(self, key):
            return self.specs.get(key, {}).get('report', False)

    def test_report_without_input_is_retained(self):
        first, value = self.consumed_report()
        self.huey.put_result('legacy', 'old-report')
        catalog = self.Catalog({
            first.id: {'report': True,
                       'input': {'key': first.id, 'task': self.report_task,
                                 'args': (1,), 'kwargs': {}}},
            'legacy': {'report': True},
        })
        audit = R.audit(self.huey, catalog=catalog, reports_all=True)
        by_key = {item['key']: item for item in audit}
        self.assertEqual(by_key['legacy']['decision'], R.MISSING_INPUT)
        self.assertTrue(by_key['legacy']['missing_input'])
        self.assertEqual(by_key['legacy']['observed']['state'], 'readable')

        receipt = R.apply(self.huey, audit, receipt_id='rcpt')
        self.assertEqual(receipt['released'], [])
        self.assertTrue(self.huey.storage.has_data_for_key('legacy'))
        self.assertFalse(self.huey.storage.has_data_for_key(first.id))

        out = R.reopen(self.huey, first.id, catalog=catalog)
        self.assertEqual(out['value'], value)
        with self.assertRaises(R.ReportUnavailable):
            R.reopen(self.huey, 'legacy', catalog=catalog)


if __name__ == '__main__':
    unittest.main()
