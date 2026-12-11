import csv
import os
import tempfile
import unittest

from dispatch import NightDispatcher
from dispatch import WorkOrderStore
from dispatch import make_queue
from dispatch import read_legacy_report
from dispatch import register_process_task
from dispatch import write_legacy_report
from dispatch.dispatcher import Reconciliation
from dispatch.report import LEGACY_STATUS
from dispatch.store import STATUS_BAD
from dispatch.store import STATUS_CLAIMED
from dispatch.store import STATUS_COMPLETE_ZERO
from dispatch.store import STATUS_NEW
from dispatch.store import STATUS_STORED


class DispatcherTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, 'work.db')
        self.queue_path = os.path.join(self.tmp.name, 'queue.db')
        self.store = WorkOrderStore(self.db_path)
        self.huey = make_queue(self.queue_path)
        self.task = register_process_task(self.huey)
        self.dispatcher = NightDispatcher(
            self.store, huey=self.huey, task_wrapper=self.task)

    def tearDown(self):
        self.store.close()
        self.huey.storage.close()
        self.tmp.cleanup()

    def _run(self, zero_groups=None):
        report = self.dispatcher.run_night(zero_groups=zero_groups)
        return report

    def test_same_number_other_workshop_high_priority_not_dropped(self):
        # 前一晚甲车间的 17 已入仓；今晚乙车间来了同号高优先级工单。
        self.store.import_rows([
            ('17', '甲车间', 1),
            ('17', '乙车间', 9),
            ('18', '甲车间', 5),
        ])
        self.store.claim_next_batch()
        self.store.confirm_stored('17', '甲车间')

        report = self._run()

        dispatched = [(item.intake_no, item.workshop)
                      for item in report.dispatched]
        # 同号不同车间是两张工单，乙车间高优先级同号件必须保留且排在最前。
        self.assertEqual(dispatched, [
            ('17', '乙车间'), ('18', '甲车间')])
        self.assertEqual(report.candidate_count, 2)
        self.assertEqual(self.store.get_status('17', '甲车间'),
                         STATUS_STORED)
        self.assertEqual(self.store.get_status('17', '乙车间'),
                         STATUS_CLAIMED)

    def test_priority_desc_then_intake_asc(self):
        self.store.import_rows([
            ('30', '甲车间', 2),
            ('10', '甲车间', 9),
            ('20', '甲车间', 9),
            ('40', '甲车间', 1),
        ])
        report = self._run()
        order = [(item.intake_no, item.priority)
                 for item in report.dispatched]
        self.assertEqual(order, [
            ('10', 9), ('20', 9), ('30', 2), ('40', 1)])

        # Huey 队列实际出队顺序与派发顺序一致。
        queued = []
        while True:
            task = self.huey.dequeue()
            if task is None:
                break
            queued.append((task.args[0], task.priority))
        self.assertEqual(queued, [
            ('10', 9), ('20', 9), ('30', 2), ('40', 1)])

    def test_numeric_intake_no_sorts_by_value_not_text(self):
        self.store.import_rows([
            ('9', '甲车间', 5),
            ('10', '甲车间', 5),
            ('100', '甲车间', 5),
        ])
        report = self._run()
        self.assertEqual(
            [item.intake_no for item in report.dispatched],
            ['9', '10', '100'])

    def test_complete_zero_group_dispatches_no_empty_task(self):
        self.store.import_rows([
            ('50', '甲车间', 3),
            ('51', '甲车间', 3),
            ('52', '甲车间', 8),
        ])
        # 50/51 已完整查过，结果为零。
        report = self._run(zero_groups=[[('50', '甲车间'),
                                         ('51', '甲车间')]])

        dispatched = [(item.intake_no, item.workshop)
                      for item in report.dispatched]
        self.assertEqual(dispatched, [('52', '甲车间')])
        self.assertEqual(
            self.store.get_status('50', '甲车间'), STATUS_COMPLETE_ZERO)
        self.assertEqual(
            self.store.get_status('51', '甲车间'), STATUS_COMPLETE_ZERO)
        self.assertEqual(self.huey.pending_count(), 1)

        # 第二轮：52 仍在队列中，不会重复派空任务；零结果组不再被领取。
        report_two = self._run()
        self.assertEqual(
            [item.intake_no for item in report_two.zero_marked], [])
        self.assertEqual(report_two.dispatched_count, 0)
        self.assertEqual(len(report_two.already_queued), 1)

        # 消费并确认 52 入仓后，第三轮没有候选也没有空任务。
        task = self.huey.dequeue()
        self.assertEqual(task.args[0], '52')
        self.store.confirm_stored('52', '甲车间')
        report_three = self._run()
        self.assertEqual(report_three.candidate_count, 0)
        self.assertEqual(report_three.dispatched_count, 0)

    def test_late_bad_row_keeps_evidence_and_can_recheck(self):
        inserted, ignored, bad = self.store.import_rows([
            ('60', '甲车间', 4),
            ('', '乙车间', 7),
            ('62', '丙车间', 'not-a-number'),
        ])
        self.assertEqual((inserted, ignored, bad), (1, 0, 2))

        report = self._run()
        # 坏行不进候选、不派发。
        self.assertEqual(
            [(item.intake_no, item.workshop)
             for item in report.dispatched], [('60', '甲车间')])

        bad_rows = self.store.list_bad_rows()
        self.assertEqual(len(bad_rows), 2)
        self.assertTrue(all(row['reason'] for row in bad_rows))
        self.assertTrue(all(row['payload'] for row in bad_rows))
        self.assertTrue(all(row['resolved'] == 0 for row in bad_rows))

        # 补核通过后坏行可重新入队并按原优先级参与下一轮。
        self.assertTrue(self.dispatcher.mark_bad('60', '甲车间', '抽检待核'))
        self.assertEqual(self.huey.pending_count(), 0)
        self.assertTrue(self.store.requeue_bad('60', '甲车间'))
        report_two = self._run()
        self.assertEqual(
            [item.intake_no for item in report_two.dispatched], ['60'])

    def test_interruption_recovery_semantics(self):
        self.store.import_rows([
            ('70', '甲车间', 5),
            ('71', '甲车间', 5),
            ('72', '甲车间', 5),
        ])
        # 模拟中断：70 已领且已入仓，71 已领未入仓，72 完全未领。
        candidates = self.store.claim_next_batch()
        self.assertEqual(len(candidates), 3)
        self.store.confirm_stored('70', '甲车间')

        # 已入仓的确认必须幂等，不会重复入仓。
        self.assertFalse(self.store.confirm_stored('70', '甲车间'))
        recovery = self.dispatcher.recover_interruption()
        self.assertEqual(recovery['stored'], 1)
        self.assertEqual(recovery['claimed'], 2)
        self.assertEqual(recovery['new'], 0)

        # 新一轮：71（claimed）可重新领取确认，72（new）继续按优先级派发。
        report = self._run()
        identities = sorted(
            (item.intake_no, item.workshop) for item in report.dispatched)
        self.assertEqual(identities, [('71', '甲车间'), ('72', '甲车间')])
        self.assertEqual(self.huey.pending_count(), 2)

    def test_legacy_three_column_report_roundtrip(self):
        report_path = os.path.join(self.tmp.name, 'legacy.csv')
        write_legacy_report(report_path, [
            ('17', '甲车间', LEGACY_STATUS),
            ('19', '乙车间', '待处理'),
        ])

        # 旧报表原文可逐行重读。
        facts = read_legacy_report(report_path)
        self.assertEqual(facts, [
            ('17', '甲车间', '已处理'), ('19', '乙车间', '待处理')])

        self.store.import_rows([
            ('17', '甲车间', 1), ('19', '乙车间', 2)])
        imported = self.dispatcher.import_legacy_report(facts)
        self.assertEqual(imported[0][3], STATUS_STORED)

        # 工单 17 甲车间的历史事实仍可重读，且今晚不再派单。
        stored_facts = self.store.read_history_facts()
        self.assertIn(
            ('17', '甲车间', '已处理', STATUS_STORED),
            [(row['intake_no'], row['workshop'],
              row['raw_status'], row['mapped_status'])
             for row in stored_facts])
        report = self._run()
        self.assertEqual(
            [item.intake_no for item in report.dispatched], ['19'])

        # 旧格式写回后三列内容不变。
        with open(report_path, encoding='utf-8') as handle:
            rows = list(csv.reader(handle))
        self.assertEqual(rows[1], ['17', '甲车间', '已处理'])

    def test_large_history_candidates_capped_and_queries_verifiable(self):
        total = 200000
        pending = 80
        rows = []
        for index in range(total):
            intake_no = '%07d' % index
            rows.append((intake_no, '甲车间', index % 10))
        inserted, _, _ = self.store.import_rows(rows)
        self.assertEqual(inserted, total)

        # 把绝大多数行推进终态，只留下不到 100 条真正待查。
        self.store._conn.execute(
            'update work_orders set status = ? where id <= ?',
            (STATUS_STORED, total - pending))
        self.store._conn.commit()

        report = self._run()
        self.assertLessEqual(report.candidate_count, 200)
        self.assertEqual(report.candidate_count, pending)
        self.assertEqual(report.dispatched_count, pending)
        self.assertEqual(self.huey.pending_count(), pending)

        # 录得的查询存在，且领取查询只触碰待处理状态。
        ops = [entry['op'] for entry in report.query_log]
        self.assertIn('claim_next_batch', ops)
        claim_entry = next(entry for entry in report.query_log
                           if entry['op'] == 'claim_next_batch')
        self.assertLessEqual(claim_entry['rows'], 200)

        reconciliation = Reconciliation(
            self.store, self.huey, report)
        self.assertTrue(reconciliation.verify(), reconciliation.errors)

        # 第二轮：候选仍是上一轮领取但仍在队列里的工单，
        # 已在 Huey 队列中的不会重复入队。
        second = self._run()
        self.assertEqual(second.candidate_count, pending)
        self.assertEqual(second.dispatched_count, 0)
        self.assertEqual(len(second.already_queued), pending)
        self.assertEqual(self.huey.pending_count(), pending)

        # 消费并确认入仓后，第三轮没有候选也没有派发。
        while True:
            task = self.huey.dequeue()
            if task is None:
                break
            self.store.confirm_stored(task.args[0], task.args[1])
        third = self._run()
        self.assertEqual(third.candidate_count, 0)
        self.assertEqual(third.dispatched_count, 0)
        self.assertEqual(self.huey.pending_count(), 0)

    def test_reconciliation_matches_formal_results(self):
        self.store.import_rows([
            ('80', '甲车间', 2), ('81', '乙车间', 7),
            ('82', '丙车间', 7),
        ])
        report = self._run(zero_groups=[[('80', '甲车间')]])
        reconciliation = Reconciliation(
            self.store, self.huey, report)
        self.assertTrue(reconciliation.verify(), reconciliation.errors)

        # 入仓确认后队列消费与库内终态一致。
        for item in report.dispatched:
            task = self.huey.dequeue()
            self.assertEqual(task.args[0], item.intake_no)
            self.assertTrue(
                self.store.confirm_stored(item.intake_no, item.workshop))
        self.assertEqual(self.huey.pending_count(), 0)
        self.assertEqual(
            self.store.status_counts().get(STATUS_STORED), 2)

    def test_full_run_is_idempotent_across_nights(self):
        self.store.import_rows([
            ('90', '甲车间', 3), ('91', '乙车间', 6)])
        first = self._run()
        self.assertEqual(first.dispatched_count, 2)
        for item in first.dispatched:
            self.huey.dequeue()
            self.store.confirm_stored(item.intake_no, item.workshop)

        second = self._run()
        self.assertEqual(second.candidate_count, 0)
        self.assertEqual(second.dispatched_count, 0)
        self.assertEqual(self.huey.pending_count(), 0)


if __name__ == '__main__':
    unittest.main()
