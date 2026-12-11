"""夜间派发编排。

流程：
1. ``WorkOrderStore.claim_next_batch`` 在 SQLite 内完成状态过滤与排序，
   只把真正待处理（new/claimed）的业务身份取回，每批最多 200 条。
2. 完整零结果组在库内标记终态并从派发名单剔除，不再派空任务。
3. 剩余身份按确认的 priority 降序、受理号升序逐条入 Huey；
   同号跨车间身份不同，高优先级同号工单不会被当成重复件丢弃。
4. 全程记录查询与派发清单，供 ``Reconciliation`` 与正式结果核对。
"""

from collections import namedtuple
import os

from huey import SqliteHuey

from dispatch.report import map_legacy_status
from dispatch.store import STATUS_BAD
from dispatch.store import STATUS_CLAIMED
from dispatch.store import STATUS_NEW
from dispatch.store import STATUS_STORED
from dispatch.store import WorkOrderStore


DispatchItem = namedtuple('DispatchItem',
                          ('intake_no', 'workshop', 'priority'))

TASK_NAME = 'process_work_order'


def make_queue(path, name='work-orders'):
    """创建基于标准库 sqlite3 的 Huey 队列（离线可用，无需 peewee）。"""
    directory = os.path.dirname(os.path.abspath(path))
    if directory and not os.path.exists(directory):
        os.makedirs(directory)
    return SqliteHuey(name=name, filename=path, results=False,
                      journal_mode=None, cache_mb=0)


def register_process_task(huey):
    @huey.task(name=TASK_NAME)
    def process_work_order(intake_no, workshop, priority=0):
        return intake_no, workshop

    return process_work_order


class RunReport(object):
    """一轮夜间作业的可核对记录。"""

    def __init__(self):
        self.claimed = []
        self.zero_marked = []
        self.excluded_bad = []
        self.already_queued = []
        self.dispatched = []
        self.purged = []
        self.queue_sizes = []
        self.query_log = []

    @property
    def candidate_count(self):
        return len(self.claimed)

    @property
    def dispatched_count(self):
        return len(self.dispatched)

    def as_dict(self):
        return {
            'claimed': [list(item) for item in self.claimed],
            'zero_marked': [list(item) for item in self.zero_marked],
            'excluded_bad': [list(item) for item in self.excluded_bad],
            'already_queued': [list(item) for item in self.already_queued],
            'dispatched': [list(item) for item in self.dispatched],
            'purged': [list(item) for item in self.purged],
            'candidate_count': self.candidate_count,
            'dispatched_count': self.dispatched_count,
            'queue_sizes': list(self.queue_sizes),
            'query_log': list(self.query_log),
        }


class Reconciliation(object):
    """把录得查询、实际派发与库内正式结果对齐核对。"""

    def __init__(self, store, huey, report):
        self.store = store
        self.huey = huey
        self.report = report
        self.errors = []

    def _identity(self, item):
        return (item[0], item[1])

    def verify(self):
        report = self.report
        self.errors = []

        if report.candidate_count > 200:
            self.errors.append(
                '传到 Python 的候选数 %s 超过 200 上限'
                % report.candidate_count)

        claimed_identities = [self._identity(item)
                              for item in report.claimed]
        if len(set(claimed_identities)) != len(claimed_identities):
            self.errors.append('候选名单中存在重复业务身份')

        zero_set = {self._identity(item) for item in report.zero_marked}
        bad_set = {self._identity(item) for item in report.excluded_bad}
        queued_set = {self._identity(item)
                      for item in report.already_queued}
        dispatched_set = {self._identity(item)
                          for item in report.dispatched}

        # 候选必须恰好被分流到四个去向，且去向之间互不重叠。
        partition = zero_set | bad_set | queued_set | dispatched_set
        if partition != set(claimed_identities):
            self.errors.append('候选分流与候选名单不一致（遗漏或越界）')
        if len(partition) != sum(len(group) for group in (
                zero_set, bad_set, queued_set, dispatched_set)):
            self.errors.append('候选去向之间存在重叠身份')

        # 本轮实际派发保持候选的相对顺序（priority 降序、受理号升序）。
        expected_order = [
            item for item in report.claimed
            if self._identity(item) in dispatched_set]
        if [tuple(item) for item in expected_order] != \
                [tuple(item) for item in report.dispatched]:
            self.errors.append('实际派发名单与候选相对顺序不一致')

        priorities = [item[2] for item in report.dispatched]
        if priorities != sorted(priorities, reverse=True):
            self.errors.append('派发顺序未按 priority 降序')

        # Huey 队列内容 = 中断遗留 + 本轮派发；顺序满足全局优先级堆性质。
        pending = self._pending()
        pending_identities = [self._identity(item) for item in pending]
        expected_identities = queued_set | dispatched_set
        if set(pending_identities) != expected_identities:
            self.errors.append(
                'Huey 队列身份 %s 与派发记录 %s 不一致'
                % (sorted(pending_identities), sorted(expected_identities)))
        pending_priorities = [item[2] for item in pending]
        if pending_priorities != sorted(pending_priorities, reverse=True):
            self.errors.append('Huey 队列未保持 priority 降序')

        for item in report.dispatched:
            status = self.store.get_status(item[0], item[1])
            if status not in (STATUS_NEW, STATUS_CLAIMED, STATUS_STORED):
                self.errors.append(
                    '已派发身份 %s 处于异常状态 %s'
                    % (self._identity(item), status))
        for item in report.zero_marked:
            if self.store.get_status(item[0], item[1]) != \
                    'complete_zero':
                self.errors.append(
                    '零结果身份 %s 未落到 complete_zero 终态'
                    % (self._identity(item),))

        if not any(entry['op'] == 'claim_next_batch'
                   for entry in report.query_log):
            self.errors.append('没有录得领取查询，无法核对')
        return not self.errors

    def _pending(self):
        result = []
        for task in self.huey.pending():
            result.append((task.args[0], task.args[1],
                           task.priority or 0))
        return result


class NightDispatcher(object):
    def __init__(self, store, huey=None, task_wrapper=None, batch_size=200):
        self.store = store
        self.batch_size = batch_size
        if huey is None:
            huey = make_queue(':memory:')
        self.huey = huey
        if task_wrapper is None:
            task_wrapper = register_process_task(huey)
        self.task_wrapper = task_wrapper

    def run_night(self, zero_groups=None):
        """执行一轮夜间分拣与派发，返回 ``RunReport``。"""
        report = RunReport()
        zero_identities = self._flatten_zero_groups(zero_groups)

        candidates = self.store.claim_next_batch(self.batch_size)
        report.claimed = [DispatchItem(*row) for row in candidates]

        if zero_identities:
            priority_lookup = {
                (row[0], row[1]): row[2] for row in candidates}
            valid_zero = [identity for identity in zero_identities
                          if identity in priority_lookup]
            if valid_zero:
                self.store.mark_zero(valid_zero)
                report.zero_marked = [
                    DispatchItem(intake_no, workshop,
                                 priority_lookup[(intake_no, workshop)])
                    for intake_no, workshop in valid_zero]

        zero_set = {(row[0], row[1]) for row in report.zero_marked}
        queued_tasks = self._queued_tasks()
        queued_identities = {
            (task.args[0], task.args[1]) for task in queued_tasks}
        purged = []
        for item in report.claimed:
            identity = (item.intake_no, item.workshop)
            status = self.store.get_status(item.intake_no, item.workshop)
            if identity in zero_set:
                continue
            if status == STATUS_BAD:
                report.excluded_bad.append(item)
                if identity in queued_identities:
                    # 判坏前可能已入队：清掉陈旧消息，补核后才允许重新派发。
                    self._purge_queued(identity, queued_tasks)
                    queued_tasks = self._queued_tasks()
                    queued_identities = {
                        (task.args[0], task.args[1])
                        for task in queued_tasks}
                    purged.append(identity)
                continue
            if identity in queued_identities:
                # 中断前已入队：保留在队列里等待消费确认，不重复派发。
                report.already_queued.append(item)
                continue
            self._enqueue(item)
            report.dispatched.append(item)
            report.queue_sizes.append(self.huey.pending_count())

        report.purged = purged
        report.query_log = list(self.store.query_log)
        return report

    def mark_bad(self, intake_no, workshop, reason):
        """判坏并清除队列里的陈旧消息，留下待补核凭据。"""
        changed = self.store.mark_bad(intake_no, workshop, reason)
        if changed:
            self._purge_queued((intake_no, workshop), self._queued_tasks())
        return changed

    def reconcile(self, report):
        return Reconciliation(self.store, self.huey, report)

    def acknowledge_stored(self, intake_no, workshop):
        """消费者入仓后的确认；幂等，已入仓不会重复入仓。"""
        return self.store.confirm_stored(intake_no, workshop)

    def recover_interruption(self):
        """中断后盘点三种身份的去向。

        - stored：已领且已入仓，保持终态，不重复入仓、不重复派单；
        - claimed：已领取尚未正式入仓，仍可被下一轮重新领取确认；
        - new：完全未领取，继续按原优先级参与分拣。
        """
        counts = self.store.status_counts()
        return {
            'stored': counts.get(STATUS_STORED, 0),
            'claimed': counts.get(STATUS_CLAIMED, 0),
            'new': counts.get(STATUS_NEW, 0),
            'complete_zero': counts.get('complete_zero', 0),
            'bad': counts.get(STATUS_BAD, 0),
        }

    def import_legacy_report(self, facts):
        """把旧三列报表的历史事实重读入库。

        工单 17 甲车间那类"已处理"行会把对应工单锁到 stored 终态，
        旧原文同时保留在 history_facts 中可随时重读。
        """
        imported = []
        for intake_no, workshop, raw_status in facts:
            mapped = map_legacy_status(raw_status)
            if mapped is None:
                mapped = STATUS_BAD
            self.store.record_history_fact(
                intake_no, workshop, raw_status, mapped,
                source='legacy_report')
            imported.append((intake_no, workshop, raw_status, mapped))
        return imported

    def _enqueue(self, item):
        task = self.task_wrapper.s(
            item.intake_no, item.workshop, priority=item.priority)
        self.huey.enqueue(task)

    def _queued_tasks(self):
        return list(self.huey.pending())

    def _purge_queued(self, identity, queued_tasks):
        """从队列移除单个身份的陈旧消息，其余任务按原优先级原样重放。"""
        remaining = [task for task in queued_tasks
                     if (task.args[0], task.args[1]) != identity]
        if len(remaining) == len(queued_tasks):
            return False
        self.huey.storage.flush_queue()
        for task in remaining:
            self.huey.storage.enqueue(
                self.huey.serialize_task(task), task.priority)
        return True

    @staticmethod
    def _flatten_zero_groups(zero_groups):
        if not zero_groups:
            return []
        identities = []
        for group in zero_groups:
            if group and isinstance(group[0], (tuple, list)):
                for identity in group:
                    identities.append(tuple(identity[:2]))
            else:
                identities.append(tuple(group[:2]))
        return identities
