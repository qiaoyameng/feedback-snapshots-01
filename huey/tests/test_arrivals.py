import datetime

from huey.contrib.arrivals import ArrivalOperations
from huey.contrib.arrivals import BusinessCalendar
from huey.contrib.arrivals import CLOSED
from huey.contrib.arrivals import COVERED
from huey.contrib.arrivals import RESOLVED
from huey.tests.base import BaseTestCase


WEDNESDAY = datetime.datetime(2026, 12, 16)
PREVIOUS_WEDNESDAY = datetime.datetime(2026, 12, 9)


def at(day, hour):
    return day.replace(hour=hour)


def weekdays(**overrides):
    hours = {day: (9, 17) for day in (0, 1, 3, 4)}
    hours.update(overrides)
    return hours


class TestArrivals(BaseTestCase):
    def setUp(self):
        super(TestArrivals, self).setUp()
        # A closes Wednesdays. B used to close Wednesdays, but a correction
        # effective this week opens 14:00-16:00.
        self.calendar_a = BusinessCalendar()
        self.calendar_a.add_version(
            '2026-01-01', weekdays(wed=()), label='a-2026')
        self.calendar_b = BusinessCalendar()
        self.calendar_b.add_version(
            '2026-11-01', weekdays(wed=()), label='b-original')
        self.calendar_b.add_version(
            '2026-12-14', weekdays(wed=((14, 16),)),
            label='b-temporary-wed')

        self.ops_a = ArrivalOperations(self.huey, 'A', self.calendar_a)
        self.ops_b = ArrivalOperations(self.huey, 'B', self.calendar_b)

    def window(self, day):
        return day, day + datetime.timedelta(days=1)

    def test_recovery_lists_only_the_real_gap(self):
        self.ops_b.record_confirmation(
            at(WEDNESDAY, 14), ref='confirmation-14')
        start, end = self.window(WEDNESDAY)

        report_a = self.ops_a.recover(start, end)
        report_b = self.ops_b.recover(start, end)

        # A is closed all day: documented, not a gap.
        self.assertEqual(report_a['gaps'], [])
        self.assertEqual([c['date'] for c in report_a['closures']],
                         [WEDNESDAY.date()])
        self.assertEqual(report_a['closures'][0]['calendar_version'],
                         'a-2026')

        # B: 14:00 keeps its original confirmation, 15:00 is the only gap.
        self.assertEqual([e['slot'].hour for e in report_b['gaps']], [15])
        by_hour = {e['slot'].hour: e for e in report_b['entries']}
        self.assertEqual(by_hour[14]['state'], COVERED)
        self.assertEqual(by_hour[14]['receipt']['ref'], 'confirmation-14')
        self.assertEqual(by_hour[15]['state'], 'assigned')

        # Exactly one Huey task is queued, and it names the 15:00 slot.
        self.assertEqual(self.huey.pending_count(), 1)
        task = self.huey.dequeue()
        self.assertEqual(task.args[0], at(WEDNESDAY, 15).isoformat())
        self.assertEqual(task.args[1], 'B:2026121615')

    def test_executed_assignment_records_receipt_and_work_log(self):
        self.ops_b.record_confirmation(
            at(WEDNESDAY, 14), ref='confirmation-14')
        start, end = self.window(WEDNESDAY)
        report = self.ops_b.recover(start, end)
        self.assertEqual(len(report['assignments']), 1)
        gap = report['assignments'][0]
        task = self.huey.dequeue()

        value = self.huey.execute(task)
        self.assertEqual(value['gap_id'], gap['gap_id'])
        self.assertTrue(value['receipt_created'])
        self.assertEqual(self.huey.pending_count(), 0)

        log = self.ops_b.work_log(start, end)
        self.assertEqual([e['slot'].hour for e in log], [14, 15])
        self.assertEqual(log[0]['state'], COVERED)
        self.assertEqual(log[1]['state'], RESOLVED)
        self.assertEqual(log[1]['gap']['status'], 'resolved')
        self.assertEqual(log[1]['receipt']['ref'], 'fill:B:2026121615')

    def test_reopen_does_not_create_duplicate_tasks_or_receipts(self):
        self.ops_b.record_confirmation(
            at(WEDNESDAY, 14), ref='confirmation-14')
        start, end = self.window(WEDNESDAY)
        self.ops_b.recover(start, end)
        # Re-running recovery and the next hourly trigger must not duplicate
        # the single real gap.
        self.ops_b.recover(start, end)
        result = self.ops_b.hourly(at(WEDNESDAY, 15))
        self.assertEqual(result['state'], 'assigned')
        self.assertFalse(result['assigned'])
        self.assertEqual(self.huey.pending_count(), 1)

        task = self.huey.dequeue()
        self.huey.execute(task)
        self.assertEqual(self.huey.pending_count(), 0)

        # Reopening history after the work ran neither re-enqueues nor adds
        # another receipt.
        self.ops_b.recover(start, end)
        self.ops_b.hourly(at(WEDNESDAY, 15))
        self.assertEqual(self.huey.pending_count(), 0)
        receipt = self.ops_b.coverage(at(WEDNESDAY, 15))
        self.assertEqual(receipt['ref'], 'fill:B:2026121615')
        log = self.ops_b.work_log(start, end)
        self.assertEqual(log[1]['state'], RESOLVED)

    def test_calendar_correction_does_not_backfill_previous_week(self):
        start, end = self.window(PREVIOUS_WEDNESDAY)
        report = self.ops_b.recover(start, end)

        # The new Wednesday window is effective this week only, so the old
        # Wednesday stays a documented closure.
        self.assertEqual(report['entries'], [])
        self.assertEqual(report['gaps'], [])
        self.assertEqual([c['date'] for c in report['closures']],
                         [PREVIOUS_WEDNESDAY.date()])
        self.assertEqual(report['closures'][0]['calendar_version'],
                         'b-original')
        self.assertEqual(self.huey.pending_count(), 0)

    def test_hourly_skips_closed_days_and_covered_slots(self):
        closed = self.ops_a.hourly(at(WEDNESDAY, 15))
        self.assertEqual(closed['state'], CLOSED)
        self.assertEqual(closed['calendar_version'], 'a-2026')
        self.assertEqual(self.huey.pending_count(), 0)

        self.ops_b.record_receipt(at(WEDNESDAY, 14), ref='receipt-14')
        covered = self.ops_b.hourly(at(WEDNESDAY, 14))
        self.assertEqual(covered['state'], COVERED)
        self.assertEqual(covered['receipt']['ref'], 'receipt-14')
        self.assertEqual(self.huey.pending_count(), 0)

        # A healthy warehouse keeps advancing with its original calendar.
        self.ops_a.hourly(at(WEDNESDAY, 10))
        self.assertEqual(self.huey.pending_count(), 0)

    def test_handover_reports_receipts_formal_gaps_and_closures(self):
        self.ops_b.record_confirmation(
            at(WEDNESDAY, 14), ref='confirmation-14')
        start, end = self.window(WEDNESDAY)
        self.ops_b.recover(start, end)

        report = self.ops_b.handover(start, end)
        self.assertEqual([r['ref'] for r in report['receipts']],
                         ['confirmation-14'])
        self.assertEqual([g['slot'] for g in report['formal_gaps']],
                         [at(WEDNESDAY, 15).isoformat()])
        self.assertEqual(report['closures'], [])

    def test_fill_task_is_registered_for_consumer_dequeue(self):
        task_class = self.ops_b.fill_arrival_gap.task_class
        key = '%s.%s' % (task_class.__module__, task_class.__name__)
        self.assertEqual(task_class.__name__, 'fill_arrival_gap_B')
        self.assertIn(key, self.huey._registry._registry)

    def test_enqueue_failure_does_not_leave_dead_assignment(self):
        calls = []

        def broken_enqueue(task):
            calls.append(task)
            raise ValueError('storage down')

        self.huey.enqueue = broken_enqueue
        self.assertRaises(ValueError, self.ops_b.assign_gap,
                          at(WEDNESDAY, 15))
        self.assertEqual(len(calls), 1)
        self.assertIsNone(self.ops_b._load(
            self.ops_b._gap_key(at(WEDNESDAY, 15))))

        # A later attempt can assign the gap once enqueueing works again.
        self.huey.enqueue = lambda task: None
        gap, created = self.ops_b.assign_gap(at(WEDNESDAY, 15))
        self.assertTrue(created)
        self.assertEqual(gap['status'], 'enqueued')
