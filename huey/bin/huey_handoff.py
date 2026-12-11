#!/usr/bin/env python
"""
Local hand-off station for Huey task receipts.

Example usage::

    # Show the durable completion state for one task.
    huey_handoff my_app.huey show --task-id 6b6f36fc-...

    # Claim a completed task for this station, printing the real receipt.
    huey_handoff my_app.huey claim --task-id 6b6f36fc-... --owner station-a

    # Confirm the hand-off, recording the delivered (possibly empty) parts.
    huey_handoff my_app.huey confirm --task-id ... --token ... --parts '[]'

    # Inspect claims left behind by a station that exited mid-hand-off.
    huey_handoff my_app.huey recover

    # Dump a re-readable JSON report for all known tasks.
    huey_handoff my_app.huey report --output handoff.json
"""
import argparse
import json
import sys

from huey.receipts import ClaimConflict
from huey.receipts import ClaimError
from huey.receipts import ClaimNotFound
from huey.receipts import AmbiguousTaskId
from huey.utils import load_class


def err(s):
    sys.stderr.write('\033[91m%s\033[0m\n' % s)


def load_huey(path):
    try:
        return load_class(path)
    except Exception:
        import os
        cur_dir = os.getcwd()
        if cur_dir not in sys.path:
            sys.path.insert(0, cur_dir)
            return load_huey(path)
        raise


def _json_default(value):
    if hasattr(value, 'to_dict'):
        return value.to_dict()
    return repr(value)


def _emit(data):
    print(json.dumps(data, indent=2, sort_keys=True, default=_json_default))


def _parse_parts(value):
    if value is None:
        return None
    return json.loads(value)


def build_parser():
    parser = argparse.ArgumentParser(
        prog='huey_handoff',
        description='Query and claim durable Huey task receipts.')
    parser.add_argument('huey', help='import path to Huey instance, e.g. '
                                     'my_app.huey')
    sub = parser.add_subparsers(dest='command', required=True)

    show = sub.add_parser('show', help='show the receipt for a task')
    show.add_argument('--task-id', required=True)
    show.add_argument('--task-name', default=None)

    report = sub.add_parser('report', help='summarize all known receipts')
    report.add_argument('--task-id', default=None)
    report.add_argument('--business-key', default=None)
    report.add_argument('--status', default=None)
    report.add_argument('--limit', type=int, default=None)
    report.add_argument('--output', default=None,
                        help='write the report to this JSON file')

    claim = sub.add_parser('claim', help='claim a task for hand-off')
    claim.add_argument('--task-id', required=True)
    claim.add_argument('--owner', required=True)
    claim.add_argument('--task-name', default=None)
    claim.add_argument('--ttl', type=float, default=60)

    renew = sub.add_parser('renew', help='extend an active claim lease')
    renew.add_argument('--task-id', required=True)
    renew.add_argument('--owner', required=True)
    renew.add_argument('--token', required=True)
    renew.add_argument('--task-name', default=None)
    renew.add_argument('--ttl', type=float, default=60)

    confirm = sub.add_parser('confirm', help='confirm a hand-off')
    confirm.add_argument('--task-id', required=True)
    confirm.add_argument('--token', required=True)
    confirm.add_argument('--task-name', default=None)
    confirm.add_argument('--parts', default=None,
                         help='JSON array of delivered parts, e.g. "[]"')
    confirm.add_argument('--no-delivery', action='store_true',
                         help='record that nothing was delivered')

    release = sub.add_parser('release', help='release a claim')
    release.add_argument('--task-id', required=True)
    release.add_argument('--token', required=True)
    release.add_argument('--task-name', default=None)

    recover = sub.add_parser(
        'recover', help='show stale claims and their completion evidence')
    recover.add_argument('--task-id', default=None)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)

    huey = load_huey(args.huey)
    handoff = huey.handoff

    try:
        if args.command == 'show':
            receipt = handoff.receipt(args.task_id,
                                      task_name=args.task_name)
            if receipt is None:
                err('No receipt for task %s' % args.task_id)
                return 2
            _emit(receipt.to_dict())

        elif args.command == 'report':
            if args.output:
                report = handoff.export(
                    args.output, task_id=args.task_id,
                    business_key=args.business_key, status=args.status,
                    limit=args.limit)
            else:
                report = handoff.report(
                    task_id=args.task_id, business_key=args.business_key,
                    status=args.status, limit=args.limit)
            _emit(report)

        elif args.command == 'claim':
            claim = handoff.claim(args.task_id, args.owner, ttl=args.ttl,
                                  task_name=args.task_name)
            receipt = handoff.receipt(args.task_id,
                                      task_name=claim.task_name)
            _emit({'claim': claim.to_dict(),
                   'receipt': receipt.to_dict() if receipt else None})

        elif args.command == 'renew':
            claim = handoff.renew(args.task_id, args.owner, args.token,
                                  ttl=args.ttl, task_name=args.task_name)
            _emit(claim.to_dict())

        elif args.command == 'confirm':
            claim = handoff.confirm(
                args.task_id, args.token, task_name=args.task_name,
                delivered=not args.no_delivery,
                delivered_parts=_parse_parts(args.parts))
            _emit(claim.to_dict())

        elif args.command == 'release':
            claim = handoff.release(args.task_id, args.token,
                                    task_name=args.task_name)
            _emit(claim.to_dict())

        elif args.command == 'recover':
            _emit([{'claim': item['claim'].to_dict(),
                    'receipt': (item['receipt'].to_dict()
                                if item['receipt'] else None),
                    'completed': item['completed'],
                    'delivered_empty': item['delivered_empty'],
                    'queue_size': item['queue_size']}
                   for item in handoff.recover(task_id=args.task_id)])
    except AmbiguousTaskId as exc:
        err(str(exc))
        return 3
    except ClaimConflict as exc:
        err('Claim conflict: %s' % exc)
        return 4
    except ClaimNotFound as exc:
        err('Claim not found: %s' % exc)
        return 5
    except ClaimError as exc:
        err('Hand-off error: %s' % exc)
        return 6

    return 0


def handoff_main():
    sys.exit(main())


if __name__ == '__main__':
    handoff_main()
