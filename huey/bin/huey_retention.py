#!/usr/bin/env python

import argparse
import json
import os
import sys

from huey.contrib import retention
from huey.utils import load_class


def load_huey(path):
    try:
        return load_class(path)
    except Exception:
        cur_dir = os.getcwd()
        if cur_dir not in sys.path:
            sys.path.insert(0, cur_dir)
            return load_huey(path)
        raise


def _print(payload):
    sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True,
                                default=repr) + '\n')


def _read_keys(values):
    keys = []
    for value in values or ():
        if os.path.exists(value):
            with open(value, 'r', encoding='utf8') as fh:
                keys.extend(line.strip() for line in fh
                            if line.strip() and not line.startswith('#'))
        else:
            keys.append(value)
    return keys


def _input_map(huey, keys):
    inputs = {}
    for key in keys:
        record = retention.get_input(huey, key)
        if record is not None:
            inputs[key] = record
    return inputs


def _load_catalog(path):
    if not path:
        return None
    import importlib
    module, attr = path.rsplit('.', 1)
    return getattr(importlib.import_module(module), attr)


def build_parser():
    parser = argparse.ArgumentParser(
        prog='huey-retention',
        description='Audit and clean Huey result-store data with receipts.')
    parser.add_argument('huey', help='import path to Huey instance, e.g. '
                                     'app.huey')
    parser.add_argument('-k', '--keep', action='append', default=[],
                        help='key or file of keys that must be retained')
    parser.add_argument('-r', '--report-key', action='append', default=[],
                        help='known historical report result key')
    parser.add_argument('-i', '--input-key', action='append', default=[],
                        help='key whose recorded input should be used')
    parser.add_argument('--catalog', help='import path to an input catalog')
    parser.add_argument('--reports-all', action='store_true',
                        help='require input before releasing any result')
    parser.add_argument('--receipt', help='receipt id')
    parser.add_argument('--json', action='store_true',
                        help='JSON output (accepted before or after command)')
    sub = parser.add_subparsers(dest='command', required=True)

    def add_json(p):
        p.add_argument('--json', action='store_true',
                       default=argparse.SUPPRESS, help='JSON output')

    p = sub.add_parser('audit', help='read-only audit; consumes nothing')
    p.add_argument('--save', help='write the audit JSON to this file')
    add_json(p)

    p = sub.add_parser('apply',
                       help='delete releasable entries, write receipt')
    p.add_argument('--audit', help='apply a previously saved audit')
    p.add_argument('--receipt-id', dest='sub_receipt_id')
    add_json(p)

    p = sub.add_parser('receipt', help='print a stored receipt')
    p.add_argument('receipt_id', nargs='?')
    p.add_argument('--receipt', dest='sub_receipt')
    add_json(p)

    p = sub.add_parser('rollback', help='restore a receipt and re-audit')
    p.add_argument('--receipt', dest='sub_receipt')
    add_json(p)

    p = sub.add_parser('reopen', help='recompute a report from stored input')
    p.add_argument('key')
    p.add_argument('--receipt', dest='sub_receipt')
    add_json(p)

    p = sub.add_parser('inspect', help='non-consuming view of keys')
    p.add_argument('keys', nargs='*')
    add_json(p)

    p = sub.add_parser('verify', help='reopen reports and show retention '
                                      'evidence from a receipt')
    p.add_argument('--receipt', dest='sub_receipt', required=True)
    p.add_argument('--key', help='report key to reopen')
    add_json(p)
    return parser


def _receipt_id(args):
    return (getattr(args, 'sub_receipt_id', None) or
            getattr(args, 'sub_receipt', None) or
            getattr(args, 'receipt_id', None) or
            getattr(args, 'receipt', None))


def main(argv=None):
    args = build_parser().parse_args(argv)
    huey = load_huey(args.huey)
    keep = _read_keys(args.keep)
    reports = _read_keys(args.report_key)
    input_keys = _read_keys(args.input_key)
    inputs = _input_map(huey, input_keys)
    catalog = _load_catalog(args.catalog)

    if args.command == 'audit':
        result = retention.audit(huey, pins=keep, keep=keep,
                                 report_keys=reports,
                                 inputs=inputs, known_keys=input_keys,
                                 catalog=catalog,
                                 reports_all=args.reports_all)
        payload = result.to_dict()
        if args.save:
            with open(args.save, 'w', encoding='utf8') as fh:
                json.dump(payload, fh, indent=2, sort_keys=True, default=repr)
        _print(payload if args.json else {
            'summary': payload['summary'],
            'reasons': payload['reasons'],
            'released': result.release_keys(),
            'retained': [
                {'key': item['key'], 'reason': item['reason'],
                 'dependent_task_id': item.get('dependent_task_id')}
                for item in result.retained()],
        })
    elif args.command == 'apply':
        if args.audit:
            with open(args.audit, 'r', encoding='utf8') as fh:
                saved = json.load(fh)
            audit = retention.Audit(
                huey, saved['items'], saved.get('references', {}), (), (),
                saved.get('reports', {}), None)
        else:
            audit = retention.audit(huey, pins=keep, keep=keep,
                                    report_keys=reports, inputs=inputs,
                                    known_keys=input_keys, catalog=catalog,
                                    reports_all=args.reports_all)
        receipt = retention.apply(huey, audit, receipt_id=args.sub_receipt_id)
        _print(receipt if args.json else {
            'receipt_id': receipt['receipt_id'],
            'summary': receipt['summary'],
            'released': receipt['released'],
            'scheduled': receipt['scheduled'],
        })
    elif args.command == 'receipt':
        receipt_id = _receipt_id(args)
        if not receipt_id:
            _print(retention.list_receipts(huey))
        else:
            _print(retention.load_receipt(huey, receipt_id))
    elif args.command == 'rollback':
        receipt_id = _receipt_id(args)
        if not receipt_id:
            raise SystemExit('rollback requires --receipt')
        _print(retention.rollback(huey, receipt_id))
    elif args.command == 'reopen':
        receipt_id = _receipt_id(args)
        receipt = None
        if receipt_id:
            receipt = retention.load_receipt(huey, receipt_id)
        _print(retention.reopen(huey, args.key, receipt=receipt,
                                catalog=catalog))
    elif args.command == 'inspect':
        _print(retention.inspect(huey, args.keys or None))
    elif args.command == 'verify':
        receipt_id = _receipt_id(args)
        _print(retention.verify(huey, receipt_id, reopen_key=args.key,
                                catalog=catalog))


if __name__ == '__main__':
    main()
