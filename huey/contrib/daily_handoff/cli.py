"""``python -m huey.contrib.daily_handoff`` 与 ``daily-handoff`` 命令行入口。

子命令覆盖交接核查的全部只读入口：

* ``scenario``  确定性回放题面完整事件链；
* ``actions``   查真实任务动作（Huey 信号 + 阶段）；
* ``runs``      查运行（默认批名来源、逻辑日期、尝试编号、停止位置、发布关系）；
* ``reports`` / ``report``  列日报 / 读日报原文；
* ``receipts``  查来源回执与失败回执；
* ``sources`` / ``audit``  查严格成品来源与被排除运行；
* ``publications`` / ``rejections``；
* ``web``       启动网页交接入口。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from .constants import (
    BATCH_SOURCE_LABELS,
    RUN_STATUS_LABELS,
    STOP_POINT_LABELS,
    TRIGGER_LABELS,
)
from .ledger import HandoffStore
from .scenario import run_acceptance_scenario
from .web import serve


def _default_state_dir() -> str:
    import os
    return os.environ.get('DAILY_HANDOFF_STATE', 'daily_handoff_state')


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def _store(args: argparse.Namespace) -> HandoffStore:
    path = Path(args.state_dir)
    if not (path / 'events.jsonl').exists():
        raise SystemExit(
            '状态目录 %s 中没有交接台账，请先运行：\n'
            '  python -m huey.contrib.daily_handoff scenario --state-dir %s'
            % (path, path))
    return HandoffStore.open(path)


def _cmd_scenario(args: argparse.Namespace) -> int:
    result = run_acceptance_scenario(args.state_dir, reset=not args.no_reset)
    summary = result.summary()
    if args.json:
        _print_json(summary)
        return 0
    print('=== Huey 日报交接场景已生成 ===')
    print('状态目录：%s' % summary['state_dir'])
    print('计数：%s' % json.dumps(summary['counts'], ensure_ascii=False))
    print('')
    print('运行编号：')
    for label, run_id in result.run_ids.items():
        print('  - %-38s %s' % (label, run_id))
    print('')
    print('严格成品来源（%d 条，各自独立来源）：' % len(summary['sources']))
    for item in summary['sources']:
        print('  * [%s] %s 日期=%s 批名=%s(%s) 尝试#%s' % (
            item['publication_id'], item['issue_no'], item['logical_date'],
            item['batch_name'], item['batch_source'], item['attempt_no']))
        print('      运行=%s 回执=%s 成品=%s 校验=%s' % (
            item['run_id'], item['receipt_id'], item['artifact'],
            'OK' if item['checksum_ok'] else 'BAD'))
    print('')
    print('排除运行（不得列为成品来源）：')
    for item in summary['excluded_runs']:
        print('  - %s %s 批名=%s 日期=%s 尝试#%s 状态=%s 停止位置=%s' % (
            item['run_id'], item['trigger'], item['batch_name'],
            item['logical_date'], item['attempt_no'], item['status'],
            item['stop_point_label'] or '—'))
        print('      原因：%s' % item['reason'])
    print('')
    print('空白批名拒收：%s' % (
        '已记录原始空白值，未伪造默认晨班' if summary['rejections'] else '无'))
    for rejection in summary['rejections']:
        print('  - %s raw=%r reason=%s' % (
            rejection['rejection_id'], rejection['raw_batch_name'],
            rejection['reason']))
    print('')
    print('网页交接入口：python -m huey.contrib.daily_handoff web --state-dir %s'
          % summary['state_dir'])
    return 0


def _cmd_actions(args: argparse.Namespace) -> int:
    store = _store(args)
    rows = store.actions(run_id=args.run, trigger=args.trigger,
                         event=args.event, kind=args.kind)
    if args.json:
        _print_json(rows)
        return 0
    for row in rows:
        detail = row.get('detail') or {}
        extra = ''
        if detail:
            extra = '  ' + json.dumps(detail, ensure_ascii=False, default=str)
        print('#%-4s %s %-14s %-28s run=%s%s' % (
            row.get('seq'), row.get('ts'), row.get('kind'),
            row.get('event'), row.get('run_id') or '-', extra))
    print('共 %d 条动作' % len(rows))
    return 0


def _cmd_runs(args: argparse.Namespace) -> int:
    store = _store(args)
    runs = store.runs(trigger=args.trigger, logical_date=args.logical_date,
                      issue_no=args.issue)
    if args.json:
        _print_json([run.to_dict() for run in runs])
        return 0
    for run in runs:
        print('%-34s [%s] %s 批名=%s(%s) 日期=%s 出件=%s 尝试#%s 状态=%s' % (
            run.run_id, run.task_name or '-',
            TRIGGER_LABELS.get(run.trigger or '', run.trigger),
            run.batch_name or '-',
            BATCH_SOURCE_LABELS.get(run.batch_source or '',
                                   run.batch_source or '-'),
            run.logical_date or '-', run.issue_no or '-',
            run.attempt_no if run.attempt_no is not None else '-',
            RUN_STATUS_LABELS.get(run.status, run.status)))
        if run.stop_point:
            print('    停止位置：%s（%s）' % (
                run.stop_point,
                STOP_POINT_LABELS.get(run.stop_point, run.stop_point)))
            if run.stop_reason:
                print('    停止原因：%s' % run.stop_reason)
        print('    成品：%s' % (
            run.artifact.relpath if run.artifact else '无'))
        print('    发布关系：%s' % (
            run.publication.publication_id if run.publication else '无'))
        print('    回执：来源=%s 失败=%s 重复投递=%d' % (
            run.receipt.receipt_id if run.receipt else '无',
            run.failure_receipt.receipt_id if run.failure_receipt else '无',
            run.duplicate_delivery_count))
    print('共 %d 次运行' % len(runs))
    return 0


def _cmd_reports(args: argparse.Namespace) -> int:
    store = _store(args)
    documents = store.report_documents(issue_no=args.issue, run_id=args.run,
                                       logical_date=args.logical_date)
    if args.json:
        _print_json([doc.to_dict() for doc in documents])
        return 0
    for doc in documents:
        artifact = doc.artifact
        print('%s | %s | 日期=%s 批名=%s 尝试#%s | run=%s | %s' % (
            artifact.title, artifact.issue_no, artifact.logical_date,
            artifact.batch_name, artifact.attempt_no, artifact.run_id,
            artifact.relpath))
    print('共 %d 份可读日报' % len(documents))
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    store = _store(args)
    selector = args.selector
    issue_no = args.issue or selector
    try:
        doc = store.read_report(
            issue_no=issue_no, run_id=args.run,
            logical_date=args.logical_date, attempt_no=args.attempt_no)
    except Exception as exc:  # 歧义/缺失时给出可操作提示
        print(str(exc), file=sys.stderr)
        return 2
    if args.metadata:
        _print_json(doc.to_dict())
    else:
        print(doc.text)
    return 0


def _cmd_receipts(args: argparse.Namespace) -> int:
    store = _store(args)
    receipts = store.receipts(receipt_type=args.type, issue_no=args.issue)
    if args.json:
        _print_json([receipt.to_dict() for receipt in receipts])
        return 0
    for receipt in receipts:
        kind = '来源回执' if receipt.receipt_type == 'source' else '失败回执'
        print('%s %s run=%s 出件=%s 批名=%s 日期=%s 尝试#%s' % (
            receipt.receipt_id, kind, receipt.run_id or '-',
            receipt.issue_no or '-', receipt.batch_name or '-',
            receipt.logical_date or '-',
            receipt.attempt_no if receipt.attempt_no is not None else '-'))
        if receipt.stop_point:
            print('    停止位置：%s；原因：%s' % (
                receipt.stop_point, receipt.reason))
        if receipt.publication_id:
            print('    发布记录：%s；成品：%s' % (
                receipt.publication_id,
                receipt.artifact['relpath'] if receipt.artifact else '-'))
        print('    原参数：%s' % json.dumps(
            receipt.original_params or {}, ensure_ascii=False, default=str))
    print('共 %d 份回执' % len(receipts))
    return 0


def _cmd_sources(args: argparse.Namespace) -> int:
    store = _store(args)
    entries = store.source_entries(issue_no=args.issue)
    if args.json:
        _print_json(entries)
        return 0
    for item in entries:
        print('%s <- 回执 %s / 发布 %s' % (
            item['artifact']['relpath'], item['receipt_id'],
            item['publication_id']))
        print('    出件=%s 日期=%s 批名=%s(%s) 触发=%s 尝试#%s run=%s 校验=%s'
              % (item['issue_no'], item['logical_date'], item['batch_name'],
                 item['batch_source'], item['trigger'], item['attempt_no'],
                 item['run_id'], 'OK' if item['artifact_checksum_ok'] else 'BAD'))
        print('    原参数=%s' % json.dumps(
            item['original_params'], ensure_ascii=False, default=str))
    print('共 %d 条严格成品来源' % len(entries))
    return 0


def _cmd_audit(args: argparse.Namespace) -> int:
    store = _store(args)
    audit = store.source_audit()
    if args.json:
        _print_json(audit)
        return 0
    print('严格来源 %d 条；排除运行 %d 个。' % (
        len(audit['sources']), len(audit['excluded_runs'])))
    for item in audit['excluded_runs']:
        print('  排除 %s（%s/%s/尝试%s）：%s' % (
            item['run_id'], item['trigger'], item['batch_name'],
            item['attempt_no'], item['reason']))
    return 0


def _cmd_publications(args: argparse.Namespace) -> int:
    store = _store(args)
    publications = store.publications(issue_no=args.issue)
    if args.json:
        _print_json([p.to_dict() for p in publications])
        return 0
    for pub in publications:
        print('%s 出件=%s 日期=%s 批名=%s 尝试#%s run=%s 成品=%s at=%s' % (
            pub.publication_id, pub.issue_no, pub.logical_date,
            pub.batch_name, pub.attempt_no, pub.run_id,
            pub.artifact_relpath, pub.published_at))
    print('共 %d 条实际发布记录' % len(publications))
    return 0


def _cmd_rejections(args: argparse.Namespace) -> int:
    store = _store(args)
    rejections = store.rejections()
    if args.json:
        _print_json([r.to_dict() for r in rejections])
        return 0
    for rejection in rejections:
        print('%s at=%s raw_batch_name=%r reason=%s' % (
            rejection.rejection_id, rejection.ts,
            rejection.raw_batch_name, rejection.reason))
    print('共 %d 条拒收记录' % len(rejections))
    return 0


def _cmd_web(args: argparse.Namespace) -> int:
    state_dir = Path(args.state_dir)
    if args.scenario or not (state_dir / 'events.jsonl').exists():
        result = run_acceptance_scenario(state_dir, reset=not args.no_reset)
        print(result.summary()['counts'])
    serve(state_dir, host=args.host, port=args.port)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='python -m huey.contrib.daily_handoff',
        description='Huey 日报交接入口：真实任务动作、可读日报与来源回执查询。')
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--state-dir', default=_default_state_dir(),
                        help='交接状态目录（默认 $DAILY_HANDOFF_STATE 或 '
                             './daily_handoff_state），可放在子命令前后')
    sub = parser.add_subparsers(dest='command', required=True)

    p_scenario = sub.add_parser(
        'scenario', parents=[common], help='回放题面完整场景并落盘')
    p_scenario.add_argument('--no-reset', action='store_true',
                           help='保留已有台账并追加（默认重建）')
    p_scenario.add_argument('--json', action='store_true')
    p_scenario.set_defaults(func=_cmd_scenario)

    p_actions = sub.add_parser(
        'actions', parents=[common], help='查询真实任务动作')
    p_actions.add_argument('--run')
    p_actions.add_argument('--trigger', choices=['operator', 'periodic'])
    p_actions.add_argument('--event')
    p_actions.add_argument('--kind')
    p_actions.add_argument('--json', action='store_true')
    p_actions.set_defaults(func=_cmd_actions)

    p_runs = sub.add_parser('runs', parents=[common], help='查询任务运行聚合视图')
    p_runs.add_argument('--trigger', choices=['operator', 'periodic'])
    p_runs.add_argument('--date', dest='logical_date')
    p_runs.add_argument('--issue')
    p_runs.add_argument('--json', action='store_true')
    p_runs.set_defaults(func=_cmd_runs)

    p_reports = sub.add_parser('reports', parents=[common], help='列出可读日报成品')
    p_reports.add_argument('--issue')
    p_reports.add_argument('--run')
    p_reports.add_argument('--date', dest='logical_date')
    p_reports.add_argument('--json', action='store_true')
    p_reports.set_defaults(func=_cmd_reports)

    p_report = sub.add_parser('report', parents=[common], help='读取一份日报原文')
    p_report.add_argument('selector', nargs='?', help='出件号，如 17D')
    p_report.add_argument('--issue')
    p_report.add_argument('--run')
    p_report.add_argument('--date', dest='logical_date')
    p_report.add_argument('--attempt', type=int, dest='attempt_no')
    p_report.add_argument('--metadata', action='store_true',
                          help='输出元数据+正文 JSON')
    p_report.set_defaults(func=_cmd_report)

    p_receipts = sub.add_parser('receipts', parents=[common], help='查询来源/失败回执')
    p_receipts.add_argument('--type', choices=['source', 'failure'])
    p_receipts.add_argument('--issue')
    p_receipts.add_argument('--json', action='store_true')
    p_receipts.set_defaults(func=_cmd_receipts)

    p_sources = sub.add_parser('sources', parents=[common], help='严格成品来源清单')
    p_sources.add_argument('--issue')
    p_sources.add_argument('--json', action='store_true')
    p_sources.set_defaults(func=_cmd_sources)

    p_audit = sub.add_parser('audit', parents=[common], help='来源审计（含排除运行与停止位置）')
    p_audit.add_argument('--json', action='store_true')
    p_audit.set_defaults(func=_cmd_audit)

    p_pubs = sub.add_parser('publications', parents=[common], help='实际发布记录')
    p_pubs.add_argument('--issue')
    p_pubs.add_argument('--json', action='store_true')
    p_pubs.set_defaults(func=_cmd_publications)

    p_rej = sub.add_parser('rejections', parents=[common], help='空白批名等拒收记录')
    p_rej.add_argument('--json', action='store_true')
    p_rej.set_defaults(func=_cmd_rejections)

    p_web = sub.add_parser('web', parents=[common], help='启动网页交接入口')
    p_web.add_argument('--host', default='127.0.0.1')
    p_web.add_argument('--port', type=int, default=8765)
    p_web.add_argument('--scenario', action='store_true',
                       help='启动前先回放完整场景')
    p_web.add_argument('--no-reset', action='store_true')
    p_web.set_defaults(func=_cmd_web)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except BrokenPipeError:  # 管道分页时优雅退出
        return 0


if __name__ == '__main__':
    raise SystemExit(main())
