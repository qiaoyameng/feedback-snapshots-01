"""夜间工单分拣派发的端到端示例。

运行：
    .venv/bin/python -m dispatch.example_night_run

演示题述全部场景：20 万历史终态、不到 100 条真正待查、同号跨车间
高优先级工单、完整零结果组、晚到坏行、中断恢复与旧三列报表重读。
"""

import os
import tempfile

from dispatch import NightDispatcher
from dispatch import WorkOrderStore
from dispatch import make_queue
from dispatch import read_legacy_report
from dispatch import register_process_task
from dispatch import write_legacy_report
from dispatch.report import LEGACY_STATUS
from dispatch.store import STATUS_STORED


def main():
    tmp = tempfile.mkdtemp(prefix='night-dispatch-')
    store = WorkOrderStore(os.path.join(tmp, 'work_orders.db'))
    huey = make_queue(os.path.join(tmp, 'huey.db'))
    task = register_process_task(huey)
    dispatcher = NightDispatcher(store, huey=huey, task_wrapper=task)

    # 20 万条历史，绝大多数已是终态。
    history = [('%07d' % i, '甲车间', i % 10) for i in range(200000)]
    store.import_rows(history)
    store._conn.execute(
        'update work_orders set status = ? where id <= ?',
        (STATUS_STORED, 199920))
    store._conn.commit()

    # 真正待查的工单：含同号跨车间高优先级件、零结果组、坏行。
    store.import_rows([
        ('17', '乙车间', 9),       # 与历史 17 甲车间同号，但身份不同
        ('200001', '甲车间', 5),
        ('200002', '甲车间', 5),   # 50/51 式完整零结果组
        ('200003', '甲车间', 3),
    ])
    inserted, _, bad = store.import_rows([
        ('200004', '丙车间', '坏优先级'),
    ])
    print('晚到坏行数:', bad)

    report = dispatcher.run_night(
        zero_groups=[[('200002', '甲车间')]])
    print('候选数（<=200）:', report.candidate_count)
    print('实际派发:', [(i.intake_no, i.workshop, i.priority)
                        for i in report.dispatched])
    print('零结果不派空任务:', report.zero_marked)
    print('坏行凭据:', [row['reason'] for row in store.list_bad_rows()])

    reconciliation = dispatcher.reconcile(report)
    print('核对结果:', '通过' if reconciliation.verify()
          else reconciliation.errors)

    # 消费队列并确认入仓；重复确认不会二次入仓。
    while True:
        queued = huey.dequeue()
        if queued is None:
            break
        dispatcher.acknowledge_stored(queued.args[0], queued.args[1])
    print('重复入仓确认返回:',
          dispatcher.acknowledge_stored('17', '乙车间'))

    # 中断恢复盘点。
    print('中断恢复盘点:', dispatcher.recover_interruption())

    # 旧三列报表：工单 17 甲车间显示已处理，历史事实仍可重读。
    legacy_path = os.path.join(tmp, 'legacy.csv')
    write_legacy_report(legacy_path, [('17', '甲车间', LEGACY_STATUS)])
    facts = read_legacy_report(legacy_path)
    dispatcher.import_legacy_report(facts)
    print('重读历史事实:', store.read_history_facts())

    store.close()
    huey.storage.close()
    print('数据库目录:', tmp)


if __name__ == '__main__':
    main()
