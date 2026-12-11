"""Command line access to a backfill settlement ledger.

The ledger path is a SQLite file, so a run can be inspected after a crash
with any SQLite client as well.

Examples
--------

Receive documents one at a time::

    python -m backfill receive --db state.sqlite \
        --message-id MSG-1 --counter 甲 --batch-no M1 --kind main --value 4

Ask what a counter's batch currently says::

    python -m backfill fact --db state.sqlite --counter 甲 --batch-no M1

Audit one message, or the whole trail::

    python -m backfill audit --db state.sqlite --message-id MSG-1
    python -m backfill audit --db state.sqlite

Issue and read a daily report::

    python -m backfill issue-daily --db state.sqlite --date 2026-12-12
    python -m backfill daily --db state.sqlite --date 2026-12-12
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from dataclasses import asdict

from .ledger import Envelope, EnvelopeError, Ledger, MessageKind


def _json(value):
    if isinstance(value, list):
        return json.dumps([asdict(item) for item in value],
                          ensure_ascii=False, indent=2)
    return json.dumps(asdict(value), ensure_ascii=False, indent=2)


def build_parser():
    parser = argparse.ArgumentParser(prog='python -m backfill')
    parser.add_argument('--db', default='backfill.sqlite',
                        help='SQLite ledger path')
    commands = parser.add_subparsers(dest='command', required=True)

    receive = commands.add_parser('receive', help='receive one document')
    receive.add_argument('--message-id', required=True)
    receive.add_argument('--counter', required=True)
    receive.add_argument('--batch-no', required=True)
    receive.add_argument('--kind', required=True,
                         choices=[kind.value for kind in MessageKind])
    receive.add_argument('--value', type=int)
    receive.add_argument('--delta', type=int)
    receive.add_argument(
        '--no-ack', action='store_true',
        help='post the document without recording the transport ack',
    )

    ack = commands.add_parser('ack', help='record only a transport ack')
    ack.add_argument('--message-id', required=True)
    ack.add_argument('--counter', required=True)
    ack.add_argument('--batch-no', required=True)
    ack.add_argument('--kind', required=True,
                     choices=[kind.value for kind in MessageKind])
    ack.add_argument('--value', type=int)
    ack.add_argument('--delta', type=int)

    fact = commands.add_parser('fact', help='read one posted fact')
    fact.add_argument('--counter', required=True)
    fact.add_argument('--batch-no', required=True)

    pending = commands.add_parser(
        'pending', help='list corrections waiting for a main document')
    pending.add_argument('--counter')
    pending.add_argument('--batch-no')

    audit = commands.add_parser('audit', help='read the audit trail')
    audit.add_argument('--message-id')
    audit.add_argument('--counter')
    audit.add_argument('--batch-no')

    return parser, commands


def from_namespace(args):
    return Envelope(
        message_id=args.message_id,
        counter=args.counter,
        batch_no=args.batch_no,
        kind=args.kind,
        value=args.value,
        delta=args.delta,
    )


def main(argv=None):
    parser, _ = build_parser()
    args = parser.parse_args(argv)
    ledger = None
    try:
        ledger = Ledger(args.db)
        if args.command == 'receive':
            result = ledger.receive(
                from_namespace(args), acknowledge=not args.no_ack)
            print(_json(result))
        elif args.command == 'ack':
            print(_json(ledger.record_transport_ack(from_namespace(args))))
        elif args.command == 'fact':
            fact = ledger.fact(args.counter, args.batch_no)
            if fact is None:
                print('null')
            else:
                print(_json(fact))
        elif args.command == 'pending':
            print(_json(ledger.awaiting_pair(
                counter=args.counter, batch_no=args.batch_no)))
        elif args.command == 'audit':
            if args.message_id:
                print(_json(ledger.message(args.message_id)))
                for event in ledger.events(args.message_id):
                    print(_json(event))
            else:
                print(_json(ledger.messages(
                    counter=args.counter, batch_no=args.batch_no)))
    except (EnvelopeError, KeyError, sqlite3.Error) as exc:
        print(f'{type(exc).__name__}: {exc}', file=sys.stderr)
        return 1
    finally:
        if ledger is not None:
            ledger.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
