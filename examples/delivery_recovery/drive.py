"""Consumer process: owns the consumer-side durable evidence.

Run as a real process::

    python -m examples.delivery_recovery.drive --root R --stream S ...
"""

import argparse
import base64
import json
import os
import sys

from .consumer_store import ConsumerStore
from .protocol import FileChannel
from .serve import memory_evidence


class Client:
    def __init__(self, control_dir, stream):
        self.channel = FileChannel(control_dir, stream)
        self.bytes_received = 0

    def call(self, **message):
        self.channel.send(message)
        reply = self.channel.recv()
        if not reply.get("ok"):
            raise RuntimeError(reply.get("why", "relay error"))
        return reply

    def close(self):
        """Release the mailbox.  The relay is stopped by its owner."""
        pass

    def read(self, epoch, start, end):
        reply = self.call(cmd="read", epoch=epoch, start=start, end=end)
        data = base64.b64decode(reply["base64"])
        self.bytes_received += len(data)
        return data

    def view(self, epoch):
        return self.call(cmd="record_view", epoch=epoch)["view"]


def _notifier(client, report):
    def notify(receipt):
        reply = client.call(cmd="record", receipt=receipt)
        if reply["status"] not in ("recorded", "duplicate"):
            raise RuntimeError(f"relay rejected receipt: {reply['why']}")
        report["receipts_offered"].append(receipt["key"])

    return notify


def _fetch(store, client, epoch, end, notify, chunk=1):
    # Continue from the end of every byte already offered, not from the
    # committed offset: an incomplete tail has been offered but not committed.
    pos = store.offset + len(store._tail)
    while pos < end:
        stop = min(end, pos + chunk)
        store.apply_bytes(epoch, client.read(epoch, pos, stop), start=pos, notify=notify)
        pos = stop


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--stream", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--control-dir", required=True)
    parser.add_argument("--holder", required=True)
    parser.add_argument("--credential", default=None)
    parser.add_argument("--chunk", type=int, default=1)
    parser.add_argument("--scenario", required=True)
    parser.add_argument("--report", required=True)
    args = parser.parse_args(argv)

    key = args.key.encode()
    client = Client(args.control_dir, args.stream)
    store = ConsumerStore(args.root, args.stream, key, args.holder)
    report = {
        "scenario": args.scenario,
        "stream_id": args.stream,
        "holder": args.holder,
        "actions": [],
        "receipts_offered": [],
    }
    rss_before = memory_evidence()

    def note(kind, **fields):
        report["actions"].append({"kind": kind, **fields})

    if args.credential:
        credential = json.loads(args.credential)
        ok, why = store.acquire(credential)
        note("takeover", ok=ok, why=why, holder=args.holder)
        if not ok:
            raise SystemExit(f"takeover refused: {why}")

    epoch = store.state["epoch"]
    record = client.view(epoch)
    body_end = record["seal"]["start"] if record["sealed"] else record["size"]
    notify = _notifier(client, report)

    if args.scenario == "catch_up":
        _fetch(store, client, epoch, body_end, notify, args.chunk)
    elif args.scenario == "partial_tail":
        if body_end > 0:
            _fetch(store, client, epoch, max(0, body_end - 3), notify, args.chunk)
            note(
                "paused_with_partial_tail",
                committed=store.committed_count,
                offset=store.offset,
            )
            _fetch(store, client, epoch, body_end, notify, args.chunk)
    elif args.scenario == "replay_tail":
        _fetch(store, client, epoch, body_end, notify, args.chunk)
        note("replay_begin", committed=store.committed_count, offset=store.offset)
        replay_from = max(0, store.offset - 8)
        replay = client.read(epoch, replay_from, min(body_end, replay_from + 8))
        before = store.committed_count
        store.apply_bytes(epoch, replay, start=replay_from, notify=notify)
        note(
            "replay_finished",
            before=before,
            after=store.committed_count,
            bytes_replayed=len(replay),
        )
    elif args.scenario == "seal_only":
        _fetch(store, client, epoch, body_end, notify, args.chunk)
    else:
        raise SystemExit(f"unknown scenario {args.scenario}")

    if record["sealed"]:
        store.close_if_sealed(record)
    plan = store.resume_plan(record)
    note("resume_plan", **{k: v for k, v in plan.items() if k != "next_read"})
    acked = client.call(cmd="acked", epoch=epoch)["acked"]
    status = client.call(cmd="status")["status"]
    report.update(
        {
            "epoch": epoch,
            "committed_count": store.committed_count,
            "offset": store.offset,
            "closed": store.state["closed"],
            "plan": plan,
            "acked": acked,
            "bytes_read": store.bytes_read,
            "bytes_received": client.bytes_received,
            "receipt_keys": [r["key"] for r in store.journal_receipts()],
            "rss_bytes": memory_evidence(),
            "rss_baseline": rss_before,
            "rss_over_baseline": max(0, memory_evidence() - rss_before),
            "relay_bytes_served": status["bytes_served"],
            "relay_receipt_count": status["receipt_count"],
        }
    )
    with open(args.report, "w", encoding="utf-8") as f:
        json.dump(report, f, sort_keys=True, indent=2)
    client.close()


if __name__ == "__main__":
    main()
