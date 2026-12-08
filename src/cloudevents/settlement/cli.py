#  Copyright 2018-Present The CloudEvents Authors
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain a
#    copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""Command line entry for daily settlement runs."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Sequence

from cloudevents.core.formats.json import JSONFormat
from cloudevents.core.v1.event import CloudEvent
from cloudevents.settlement.engine import SettlementEngine
from cloudevents.settlement.exceptions import (
    ReceiptsPendingError,
    SettlementIncompleteError,
)
from cloudevents.settlement.inbox import EventInbox


def _parse_expected(raw: str) -> dict[str, int]:
    expected: dict[str, int] = {}
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        source, count = item.split("=", 1)
        expected[source.strip()] = int(count)
    return expected


def _cmd_ingest(args: argparse.Namespace) -> int:
    fmt = JSONFormat()
    with EventInbox(args.db) as inbox:
        batch = []
        created = 0
        with open(args.events, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                batch.append(fmt.read(CloudEvent, line.encode("utf-8")))
                if len(batch) >= args.batch_size:
                    created += inbox.ingest_batch(batch)
                    batch.clear()
        if batch:
            created += inbox.ingest_batch(batch)
    print(json.dumps({"ingested": created}, indent=2))
    return 0


def _cmd_settle(args: argparse.Namespace) -> int:
    expected = _parse_expected(args.expected)
    with EventInbox(args.db) as inbox:
        engine = SettlementEngine(inbox, args.archive, args.secret.encode("utf-8"))
        try:
            manifest = engine.settle(args.day, expected, force_publish=args.force)
        except (SettlementIncompleteError, ReceiptsPendingError) as error:
            print(json.dumps({"blocked": str(error)}, indent=2))
            return 2
    print(json.dumps(manifest.to_dict(), indent=2))
    return 0


def _cmd_patch(args: argparse.Namespace) -> int:
    with EventInbox(args.db) as inbox:
        engine = SettlementEngine(inbox, args.archive, args.secret.encode("utf-8"))
        manifest = engine.patch(args.day, args.source, args.seq_from, args.seq_to)
    print(json.dumps(manifest.to_dict(), indent=2))
    return 0


def _cmd_reopen(args: argparse.Namespace) -> int:
    with EventInbox(args.db) as inbox:
        engine = SettlementEngine(inbox, args.archive, args.secret.encode("utf-8"))
        reopened = engine.reopen(args.day, args.version)
    print(
        json.dumps(
            {
                "verified": reopened.verified,
                "signature_valid": reopened.signature_valid,
                "event_digest_valid": reopened.event_digest_valid,
                "receipts_digest_valid": reopened.receipts_digest_valid,
                "chain_valid": reopened.chain_valid,
                "manifest": reopened.manifest.to_dict(),
            },
            indent=2,
        )
    )
    return 0


def _cmd_receipts(args: argparse.Namespace) -> int:
    with EventInbox(args.db) as inbox:
        receipts = inbox.all_receipts(args.day)
    print(
        json.dumps(
            {source: receipt.to_dict() for source, receipt in receipts.items()},
            indent=2,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m cloudevents.settlement",
        description="Crash-resilient CloudEvents daily settlement entry",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    ingest = subparsers.add_parser("ingest", help="ingest JSONL CloudEvents")
    ingest.add_argument("--db", required=True)
    ingest.add_argument("--events", required=True, help="JSONL event file")
    ingest.add_argument("--batch-size", type=int, default=1000)
    ingest.set_defaults(func=_cmd_ingest)

    settle = subparsers.add_parser("settle", help="seal a settlement manifest")
    settle.add_argument("--db", required=True)
    settle.add_argument("--archive", required=True)
    settle.add_argument("--day", required=True)
    settle.add_argument(
        "--expected",
        required=True,
        help="declared source positions, e.g. source-a=10000,source-b=10000",
    )
    settle.add_argument("--secret", default="settlement-secret")
    settle.add_argument("--force", action="store_true")
    settle.set_defaults(func=_cmd_settle)

    patch = subparsers.add_parser("patch", help="seal a narrow late-slice revision")
    patch.add_argument("--db", required=True)
    patch.add_argument("--archive", required=True)
    patch.add_argument("--day", required=True)
    patch.add_argument("--source", required=True)
    patch.add_argument("--seq-from", type=int, required=True)
    patch.add_argument("--seq-to", type=int, required=True)
    patch.add_argument("--secret", default="settlement-secret")
    patch.set_defaults(func=_cmd_patch)

    reopen = subparsers.add_parser("reopen", help="reopen and verify a sealed manifest")
    reopen.add_argument("--db", required=True)
    reopen.add_argument("--archive", required=True)
    reopen.add_argument("--day", required=True)
    reopen.add_argument("--version", type=int, default=None)
    reopen.add_argument("--secret", default="settlement-secret")
    reopen.set_defaults(func=_cmd_reopen)

    receipts = subparsers.add_parser(
        "receipts", help="show per-source consumption receipts"
    )
    receipts.add_argument("--db", required=True)
    receipts.add_argument("--day", required=True)
    receipts.set_defaults(func=_cmd_receipts)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
