import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from huey import MemoryHuey
from huey.receipts import AmbiguousTaskId
from huey.receipts import ClaimConflict
from huey.receipts import ClaimNotFound
from huey.receipts import CLAIM_CONFIRMED
from huey.receipts import CLAIM_RELEASED
from huey.receipts import NOTIFY_CONFIRMED
from huey.receipts import NOTIFY_STORED
from huey.receipts import RESULT_EMPTY_LIST
from huey.receipts import RESULT_NONE
from huey.receipts import RESULT_PARTS
from huey.receipts import RESULT_VALUE
from huey.receipts import STATUS_CANCELED
from huey.receipts import STATUS_COMPLETE
from huey.receipts import STATUS_ERROR
from huey.receipts import STATUS_EXPIRED
from huey.receipts import STATUS_PENDING
from huey.receipts import STATUS_REVOKED
from huey.receipts import STATUS_RUNNING
from huey.receipts import TaskReceipt
from huey.tests.base import BaseTestCase


class ReceiptBase(BaseTestCase):
    def get_huey(self):
        return MemoryHuey('handoff-test', utc=False)

    def run_next(self, timestamp=None):
        task = self.huey.dequeue()
        self.assertTrue(task is not None)
        return self.huey.execute(task, timestamp=timestamp)


class TestReceiptClassification(ReceiptBase):
    def test_status_aliases_normalize(self):
        receipt = TaskReceipt('t1', 'task', status='success',
                              result_state='zero')
        self.assertEqual(str(receipt.status), STATUS_COMPLETE)
        self.assertEqual(receipt.status, STATUS_COMPLETE)
        self.assertEqual(str(receipt.result_state), RESULT_EMPTY_LIST)
        self.assertEqual(receipt.result_state, RESULT_EMPTY_LIST)
        self.assertEqual(receipt.to_dict()['status'], STATUS_COMPLETE)
        self.assertEqual(receipt.to_dict()['result_state'],
                         RESULT_EMPTY_LIST)

    def test_pending_task_has_receipt_but_no_result(self):
        @self.huey.task()
        def add(a, b):
            return a + b

        result = add(1, 2)
        receipt = self.huey.get_receipt(result.id)
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt.status, STATUS_PENDING)
        self.assertFalse(receipt.finished)
        self.assertIsNone(receipt.result_state)
        self.assertIsNone(self.huey.result(result.id))
        self.assertEqual(self.huey.task_status(result.id), STATUS_PENDING)

    def test_successful_none_is_not_pending(self):
        @self.huey.task()
        def nothing():
            return None

        result = nothing()
        self.assertIsNone(self.run_next())
        receipt = self.huey.get_receipt(result.id)
        self.assertEqual(receipt.status, STATUS_COMPLETE)
        self.assertEqual(receipt.result_state, RESULT_NONE)
        self.assertTrue(receipt.finished)
        self.assertFalse(receipt.has_result)
        # The result store is empty because store_none is False.
        self.assertEqual(self.huey.result_count(), 0)
        self.assertIsNone(self.huey.result(result.id))
        # But the durable receipt still proves completion.
        self.assertEqual(self.huey.task_status(result.id), STATUS_COMPLETE)
        self.assertEqual(receipt.outcome, 'no_result')

    def test_successful_none_with_store_none(self):
        self.huey.store_none = True

        @self.huey.task()
        def nothing():
            return None

        result = nothing()
        self.run_next()
        self.assertEqual(self.huey.result_count(), 1)
        self.assertIsNone(self.huey.result(result.id))
        receipt = self.huey.get_receipt(result.id)
        self.assertEqual(receipt.status, STATUS_COMPLETE)
        self.assertEqual(receipt.result_state, RESULT_NONE)
        self.assertTrue(receipt.has_result)

    def test_empty_list_is_distinct_from_none(self):
        @self.huey.task()
        def empty():
            return []

        result = empty()
        self.assertEqual(self.run_next(), [])
        receipt = self.huey.get_receipt(result.id)
        self.assertEqual(receipt.status, STATUS_COMPLETE)
        self.assertEqual(receipt.result_state, RESULT_EMPTY_LIST)
        self.assertEqual(receipt.parts, [])
        self.assertEqual(receipt.parts_count, 0)
        self.assertTrue(receipt.has_parts)
        # Result store still holds [] (not None) on a first read.
        self.assertEqual(self.huey.result(result.id), [])
        # Reading consumed the result value, the receipt remains.
        self.assertIsNone(self.huey.result(result.id))
        receipt2 = self.huey.get_receipt(result.id)
        self.assertEqual(receipt2.result_state, RESULT_EMPTY_LIST)

    def test_parts_value(self):
        @self.huey.task()
        def parts():
            return ['p1', 'p2']

        result = parts()
        self.run_next()
        receipt = self.huey.get_receipt(result.id)
        self.assertEqual(receipt.result_state, RESULT_PARTS)
        self.assertEqual(receipt.parts, ['p1', 'p2'])
        self.assertEqual(receipt.parts_count, 2)

    def test_normal_non_empty_value_preserved(self):
        @self.huey.task()
        def add(a, b):
            return a + b

        result = add(4, 5)
        self.assertEqual(self.run_next(), 9)
        self.assertEqual(result(), 9)
        receipt = self.huey.get_receipt(result.id)
        self.assertEqual(receipt.status, STATUS_COMPLETE)
        self.assertEqual(receipt.result_state, RESULT_VALUE)
        self.assertEqual(receipt.result, 9)

    def test_error_receipt(self):
        @self.huey.task()
        def boom():
            raise ValueError('kapow')

        result = boom()
        self.run_next()
        receipt = self.huey.get_receipt(result.id)
        self.assertEqual(receipt.status, STATUS_ERROR)
        self.assertEqual(receipt.error['error'], "ValueError('kapow')")
        self.assertFalse(receipt.finished is False)

    def test_revoked_receipt(self):
        @self.huey.task()
        def add(a, b):
            return a + b

        result = add(1, 2)
        result.revoke()
        self.run_next()
        receipt = self.huey.get_receipt(result.id)
        self.assertEqual(receipt.status, STATUS_REVOKED)

    def test_expired_receipt(self):
        import datetime
        @self.huey.task()
        def add(a, b):
            return a + b

        result = add(1, 2)
        past = datetime.datetime.now() - datetime.timedelta(seconds=10)
        task = self.huey.dequeue()
        task.expires_resolved = past
        self.huey.execute(task)
        receipt = self.huey.get_receipt(result.id)
        self.assertEqual(receipt.status, STATUS_EXPIRED)

    def test_canceled_receipt(self):
        from huey.exceptions import CancelExecution

        @self.huey.task()
        def cancel():
            raise CancelExecution()

        result = cancel()
        self.run_next()
        receipt = self.huey.get_receipt(result.id)
        self.assertEqual(receipt.status, STATUS_CANCELED)

    def test_retry_keeps_pending_then_completes(self):
        @self.huey.task(retries=1)
        def flaky(n):
            if n == 0:
                raise ValueError('retry me')
            return 'ok'

        result = flaky(0)
        from huey.exceptions import RetryTask
        # First execution fails but has a retry, receipt is not terminal.
        self.run_next()
        receipt = self.huey.get_receipt(result.id)
        self.assertEqual(receipt.status, STATUS_RUNNING)
        self.assertTrue(receipt.retrying)
        self.assertFalse(receipt.finished)

        task = self.huey.dequeue()
        # Simulate success on retry by mutating the payload.
        task.args = (1,)
        self.huey.execute(task)
        receipt = self.huey.get_receipt(result.id)
        self.assertEqual(receipt.status, STATUS_COMPLETE)
        self.assertFalse(receipt.retrying)

    def test_periodic_tasks_do_not_accumulate_receipts(self):
        from huey import crontab

        @self.huey.periodic_task(crontab(minute='0'))
        def tick():
            return 1

        task = tick.s()
        self.huey.execute(task)
        self.assertEqual(self.huey.receipts(), [])

    def test_receipts_tracked_without_result_store(self):
        self.huey.results = False

        @self.huey.task()
        def nothing():
            return None

        result = nothing.s(id='no-store')
        self.huey.enqueue(result)
        self.run_next()
        receipt = self.huey.get_receipt('no-store')
        self.assertEqual(receipt.status, STATUS_COMPLETE)
        self.assertEqual(receipt.result_state, RESULT_NONE)
        self.assertFalse(receipt.has_result)


class TestStoreNoneOffAndOn(ReceiptBase):
    """Four outcomes must remain distinct with receipts both ways."""

    def _run_matrix(self, store_none):
        self.huey.store_none = store_none

        @self.huey.task()
        def never_runs():
            return 'x'

        @self.huey.task()
        def nothing():
            return None

        @self.huey.task()
        def empty():
            return []

        @self.huey.task()
        def normal():
            return 'package'

        pending = never_runs()
        none_r = nothing()
        empty_r = empty()
        normal_r = normal()

        # Execute everything but the first task. Dequeuing without executing
        # leaves that task's receipt untouched, proving it is still pending.
        executed = {none_r.id, empty_r.id, normal_r.id}
        pending_seen = None
        for _ in range(4):
            task = self.huey.dequeue()
            self.assertIsNotNone(task)
            if task.id in executed:
                self.huey.execute(task)
            else:
                pending_seen = task
        self.assertEqual(pending_seen.id, pending.id)
        self.assertEqual(self.huey.pending_count(), 0)

        receipts = {r.task_id: r for r in self.huey.receipts()}
        self.assertEqual(receipts[pending.id].status, STATUS_PENDING)
        self.assertEqual(receipts[none_r.id].status, STATUS_COMPLETE)
        self.assertEqual(receipts[none_r.id].result_state, RESULT_NONE)
        self.assertEqual(receipts[empty_r.id].status, STATUS_COMPLETE)
        self.assertEqual(receipts[empty_r.id].result_state, RESULT_EMPTY_LIST)
        self.assertEqual(receipts[normal_r.id].status, STATUS_COMPLETE)
        self.assertEqual(receipts[normal_r.id].result_state, RESULT_VALUE)
        return pending, none_r, empty_r, normal_r

    def test_matrix_store_none_off(self):
        self._run_matrix(False)

    def test_matrix_store_none_on(self):
        self._run_matrix(True)

    def test_reenqueue_same_id_clears_stale_completion(self):
        @self.huey.task()
        def empty():
            return []

        first = empty.s(id='reused')
        self.huey.enqueue(first)
        self.run_next()
        self.assertEqual(self.huey.get_receipt('reused').result_state,
                         RESULT_EMPTY_LIST)

        # Re-dispatch the same task id: it must read as pending, not as the
        # previous empty-list completion.
        self.huey.enqueue(empty.s(id='reused'))
        receipt = self.huey.get_receipt('reused')
        self.assertEqual(receipt.status, STATUS_PENDING)
        self.assertIsNone(receipt.result_state)
        self.assertIsNone(receipt.parts)
        self.assertFalse(receipt.has_result)

    def test_result_values_after_receipts(self):
        self.huey.store_none = True
        @self.huey.task()
        def nothing():
            return None
        r = nothing()
        self.run_next()
        self.assertEqual(r(), None)
        self.assertEqual(self.huey.get_receipt(r.id).status, STATUS_COMPLETE)


class TestNotificationRace(ReceiptBase):
    def test_stored_but_unconfirmed_is_not_empty(self):
        @self.huey.task()
        def deliver():
            return ['part-a']

        result = deliver()
        self.run_next()
        receipt = self.huey.get_receipt(result.id)
        self.assertEqual(receipt.notification_state, NOTIFY_CONFIRMED)

    def test_late_notification_window(self):
        # Simulate the window in which the executor stored the result but the
        # receiver's station has not yet observed the completion signal.
        @self.huey.task()
        def deliver():
            return []

        result = deliver()
        self.run_next()

        # Rewind the receipt to the pre-confirmation state.
        receipt = self.huey.get_receipt(result.id)
        receipt.notification_state = NOTIFY_STORED
        self.huey._save_receipt(result.task, receipt)

        receipt = self.huey.get_receipt(result.id)
        self.assertTrue(receipt.notification_pending)
        self.assertFalse(receipt.notification_confirmed)
        # Crucially, it is still a completed empty-list receipt, not "no data".
        self.assertEqual(receipt.status, STATUS_COMPLETE)
        self.assertEqual(receipt.result_state, RESULT_EMPTY_LIST)
        self.assertTrue(receipt.is_empty)
        # And it is not mistaken for a receiptless / empty result.
        self.assertNotEqual(receipt.outcome, 'no_result')

    def test_delayed_completion_signal_keeps_evidence(self):
        @self.huey.task()
        def deliver():
            return None

        result = deliver()
        self.run_next()
        receipt = self.huey.get_receipt(result.id)
        # The result store is empty (store_none=False) but the signal confirms
        # a real completion with no result.
        self.assertEqual(receipt.notification_state, NOTIFY_CONFIRMED)
        self.assertEqual(receipt.result_state, RESULT_NONE)
        self.assertEqual(self.huey.result_count(), 0)


class TestCompression(ReceiptBase):
    def test_receipts_with_gzip_compression(self):
        self.huey.serializer = type(self.huey.serializer)(compression=True)
        self.huey.storage.flush_all()

        @self.huey.task()
        def empty():
            return []

        @self.huey.task()
        def normal():
            return 'x'

        e = empty()
        n = normal()
        self.run_next()
        self.run_next()

        # Force a fresh deserialization of persisted receipt bytes.
        self.huey._receipt_ledger = self.huey._receipt_ledger.__class__(self.huey)
        er = self.huey.get_receipt(e.id)
        nr = self.huey.get_receipt(n.id)
        self.assertEqual(er.result_state, RESULT_EMPTY_LIST)
        self.assertEqual(nr.result_state, RESULT_VALUE)


class TestRestartAndReRead(ReceiptBase):
    def test_receipt_survives_result_consumption(self):
        @self.huey.task()
        def add(a, b):
            return a + b

        result = add(2, 3)
        self.run_next()
        self.assertEqual(result(), 5)
        self.assertEqual(self.huey.result_count(), 0)
        receipt = self.huey.get_receipt(result.id)
        self.assertEqual(receipt.status, STATUS_COMPLETE)
        self.assertEqual(receipt.result, 5)

    def test_business_key_can_be_queried(self):
        @self.huey.task()
        def add(a, b):
            return a + b

        r = add.s(1, 2, handoff_key='ORDER-42')
        result = self.huey.enqueue(r)
        self.run_next()
        matches = self.huey.receipts(business_key='ORDER-42')
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].task_id, result.id)
        self.assertEqual(matches[0].status, STATUS_COMPLETE)


class TestSameIdDifferentTasks(ReceiptBase):
    def test_same_id_different_task_names(self):
        @self.huey.task()
        def deliver_a():
            return []

        @self.huey.task(name='deliver_one')
        def deliver_b():
            return None

        ra = deliver_a.s(id='same-id')
        rb = deliver_b.s(id='same-id')
        self.huey.enqueue(ra)
        self.huey.enqueue(rb)
        self.run_next()
        self.run_next()

        # Explicit task_name disambiguates.
        receipt_a = self.huey.get_receipt('same-id', task_name=ra.name)
        receipt_b = self.huey.get_receipt('same-id', task_name=rb.name)
        self.assertEqual(receipt_a.result_state, RESULT_EMPTY_LIST)
        self.assertEqual(receipt_b.result_state, RESULT_NONE)
        self.assertEqual(receipt_a.task_name, ra.name)
        self.assertEqual(receipt_b.task_name, rb.name)

    def test_same_id_ambiguous_without_name(self):
        @self.huey.task()
        def one():
            return 1
        @self.huey.task()
        def two():
            return 2

        self.huey.enqueue(one.s(id='dup'))
        self.huey.enqueue(two.s(id='dup'))
        self.run_next()
        self.run_next()
        with self.assertRaises(AmbiguousTaskId):
            self.huey.get_receipt('dup')
        both = self.huey.receipts(task_id='dup')
        self.assertEqual(len(both), 2)

    def test_legacy_key_still_reads(self):
        # A receipt written before the task-name component existed remains
        # readable through the bare id key.
        receipt = TaskReceipt('old-id', 'legacy.task', status=STATUS_COMPLETE,
                             result_state=RESULT_NONE)
        self.huey.storage.put_receipt(
            self.huey.receipt_key('old-id'),
            self.huey.serializer.serialize(receipt))
        self.assertEqual(self.huey.get_receipt('old-id').status,
                         STATUS_COMPLETE)


class TestClaims(ReceiptBase):
    def _completed_empty(self):
        @self.huey.task()
        def empty():
            return []
        result = empty()
        self.run_next()
        return result

    def test_claim_and_confirm_empty_parts(self):
        result = self._completed_empty()
        claim = self.huey.handoff.claim(result.id, 'station-a', ttl=60)
        self.assertEqual(claim.owner, 'station-a')
        self.assertTrue(claim.active)

        confirmed = self.huey.handoff.confirm(
            result.id, claim.token, delivered_parts=[])
        self.assertEqual(confirmed.status, CLAIM_CONFIRMED)
        self.assertTrue(confirmed.delivered)
        self.assertEqual(confirmed.delivered_parts, [])
        self.assertEqual(confirmed.delivered_parts_count, 0)
        self.assertEqual(confirmed.delivered_result_state, RESULT_EMPTY_LIST)

    def test_claim_conflict(self):
        result = self._completed_empty()
        self.huey.handoff.claim(result.id, 'station-a', ttl=60)
        with self.assertRaises(ClaimConflict):
            self.huey.handoff.claim(result.id, 'station-b', ttl=60)

    def test_claim_missing_receipt(self):
        with self.assertRaises(ClaimNotFound):
            self.huey.handoff.claim('no-such-task', 'station-a')

    def test_claim_unknown_token(self):
        result = self._completed_empty()
        self.huey.handoff.claim(result.id, 'station-a')
        with self.assertRaises(ClaimNotFound):
            self.huey.handoff.confirm(result.id, 'bogus')

    def test_release_then_reclaim(self):
        result = self._completed_empty()
        claim = self.huey.handoff.claim(result.id, 'station-a')
        released = self.huey.handoff.release(result.id, claim.token)
        self.assertEqual(released.status, CLAIM_RELEASED)
        claim_b = self.huey.handoff.claim(result.id, 'station-b')
        self.assertEqual(claim_b.owner, 'station-b')

    def test_crashed_claim_is_recoverable_without_reenqueue(self):
        result = self._completed_empty()
        claim = self.huey.handoff.claim(result.id, 'station-a', ttl=-1)
        # Force expiry.
        claim.expires_at = '2000-01-01T00:00:00+00:00'
        self.huey._save_claim(None, claim)

        pending_before = self.huey.pending_count()
        recovered = self.huey.handoff.recover(task_id=result.id)
        self.assertEqual(len(recovered), 1)
        item = recovered[0]
        self.assertTrue(item['completed'])
        self.assertTrue(item['delivered_empty'])
        self.assertEqual(item['receipt'].result_state, RESULT_EMPTY_LIST)
        self.assertEqual(item['receipt'].parts, [])
        # Recovery is read-only: no old task was re-enqueued.
        self.assertEqual(self.huey.pending_count(), pending_before)

        # A second station can now take over the stale claim.
        new_claim = self.huey.handoff.claim(result.id, 'station-b')
        self.assertEqual(new_claim.owner, 'station-b')

    def test_two_stations_read_same_result(self):
        result = self._completed_empty()
        # Both stations can independently read the durable receipt.
        a = self.huey.handoff.receipt(result.id)
        b = self.huey.handoff.receipt(result.id)
        self.assertEqual(a.result_state, RESULT_EMPTY_LIST)
        self.assertEqual(b.result_state, RESULT_EMPTY_LIST)
        self.assertEqual(a.parts, b.parts)


class TestConsumerReceipts(ReceiptBase):
    def test_consumer_thread_receipt(self):
        @self.huey.task()
        def empty():
            return []

        result = empty()
        with self.consumer_context(workers=1):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                receipt = self.huey.get_receipt(result.id)
                if receipt is not None and receipt.finished:
                    break
                time.sleep(0.01)
        receipt = self.huey.get_receipt(result.id)
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt.status, STATUS_COMPLETE)
        self.assertEqual(receipt.result_state, RESULT_EMPTY_LIST)
        self.assertEqual(receipt.notification_state, NOTIFY_CONFIRMED)


class TestReport(ReceiptBase):
    def test_report_summarizes_outcomes(self):
        @self.huey.task()
        def empty():
            return []
        @self.huey.task()
        def nothing():
            return None
        @self.huey.task()
        def hold():
            return 'x'

        e = empty()
        n = nothing()
        p = hold()
        self.run_next()
        self.run_next()

        report = self.huey.handoff.report()
        summary = report['summary']
        self.assertEqual(summary['empty_list'], 1)
        self.assertEqual(summary['no_result'], 1)
        self.assertEqual(summary['pending'], 1)
        self.assertEqual(summary['finished'], 2)
        ids = {r['task_id'] for r in report['receipts']}
        self.assertEqual(ids, {e.id, n.id, p.id})

    def test_export_is_readable_json(self):
        @self.huey.task()
        def empty():
            return []
        result = empty()
        self.run_next()

        path = os.path.join(tempfile.mkdtemp(), 'handoff.json')
        try:
            self.huey.export_handoff(path, task_id=result.id)
            with open(path) as fh:
                data = json.load(fh)
            self.assertEqual(data['receipts'][0]['result_state'],
                             RESULT_EMPTY_LIST)
        finally:
            shutil.rmtree(os.path.dirname(path), ignore_errors=True)


class TestFlush(ReceiptBase):
    def test_flush_all_clears_receipts(self):
        @self.huey.task()
        def empty():
            return []
        result = empty()
        self.run_next()
        self.huey.handoff.claim(result.id, 'station-a')
        self.huey.flush()
        self.assertEqual(self.huey.receipts(), [])
        self.assertEqual(self.huey.handoff.claims(include_closed=True), [])

    def test_flush_results_keeps_receipts(self):
        @self.huey.task()
        def empty():
            return []
        result = empty()
        self.run_next()
        self.huey.storage.flush_results()
        self.assertEqual(self.huey.get_receipt(result.id).result_state,
                         RESULT_EMPTY_LIST)


class TestSqliteReceipts(unittest.TestCase):
    def setUp(self):
        from huey import SqliteHuey
        self.tmpdir = tempfile.mkdtemp()
        self.huey = SqliteHuey('sqlite-handoff',
                               filename=os.path.join(self.tmpdir, 'test.db'))

    def tearDown(self):
        self.huey.storage.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_receipts_in_sqlite(self):
        @self.huey.task()
        def empty():
            return []
        @self.huey.task()
        def nothing():
            return None

        e = empty()
        n = nothing()
        self.huey.execute(self.huey.dequeue())
        self.assertIsNone(self.huey.execute(self.huey.dequeue()))

        # Reconnect to ensure receipts are durable, not cached.
        self.huey.storage.close()
        self.huey.storage.conn

        self.assertEqual(self.huey.get_receipt(e.id).result_state,
                         RESULT_EMPTY_LIST)
        self.assertEqual(self.huey.get_receipt(n.id).result_state,
                         RESULT_NONE)
        claim = self.huey.handoff.claim(e.id, 'station-a')
        self.assertEqual(claim.status, 'claimed')


class TestCli(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db = os.path.join(self.tmpdir, 'cli.db')
        self.script = os.path.join(self.tmpdir, 'cli_app.py')
        with open(self.script, 'w') as fh:
            fh.write(
                "from huey import SqliteHuey\n"
                "huey = SqliteHuey('cli-handoff', filename=%r)\n" % self.db)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _run(self, *args):
        env = dict(os.environ)
        env['PYTHONPATH'] = os.pathsep.join(
            [self.tmpdir, os.getcwd(), env.get('PYTHONPATH', '')])
        proc = subprocess.run(
            [sys.executable, '-m', 'huey.bin.huey_handoff'] + list(args),
            cwd=self.tmpdir, env=env, capture_output=True, text=True)
        return proc

    def test_cli_roundtrip(self):
        # Prepare a completed task using the same sqlite database.
        from huey import SqliteHuey
        import importlib.util
        spec = importlib.util.spec_from_file_location('cli_app', self.script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        huey = mod.huey

        @huey.task()
        def empty():
            return []

        result = empty()
        huey.execute(huey.dequeue())
        huey.storage.close()

        proc = self._run('cli_app.huey', 'show', '--task-id', result.id)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data['result_state'], RESULT_EMPTY_LIST)

        proc = self._run('cli_app.huey', 'claim', '--task-id', result.id,
                         '--owner', 'station-a')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        claim = json.loads(proc.stdout)['claim']
        self.assertEqual(claim['owner'], 'station-a')

        proc = self._run('cli_app.huey', 'confirm', '--task-id', result.id,
                         '--token', claim['token'], '--parts', '[]')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        confirmed = json.loads(proc.stdout)
        self.assertEqual(confirmed['status'], 'confirmed')
        self.assertEqual(confirmed['delivered_parts'], [])

        proc = self._run('cli_app.huey', 'report', '--task-id', result.id)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report['summary']['empty_list'], 1)

    def test_cli_missing_task(self):
        proc = self._run('cli_app.huey', 'show', '--task-id', 'nope')
        self.assertEqual(proc.returncode, 2)
        self.assertIn('No receipt', proc.stderr)
