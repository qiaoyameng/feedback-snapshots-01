"""Relay process: owns the producer-side durable evidence.

Run as a real process::

    python -m examples.delivery_recovery.serve --root R --stream S \
        --control-dir D --key K

It waits on a named request FIFO and answers on the reply FIFO.  Receipts are
never inferred from bytes: only a receipt whose signed key names this stream
is recorded.
"""

import argparse
import base64
import json
import os
import sys
import threading
import time

from . import contract
from .protocol import FileChannel
from .relay_store import RelayStore


def memory_evidence():
    """Current RSS of this process, read from the OS rather than the Python heap."""
    try:
        with open("/proc/self/statm", "rb") as f:
            fields = f.read().split()
        return int(fields[1]) * os.sysconf("SC_PAGE_SIZE")
    except (FileNotFoundError, IndexError):
        import resource

        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return peak if sys.platform == "darwin" else peak * 1024


class RelayService:
    def __init__(self, root, stream_id, key, control_dir, status_file=None, rss_file=None):
        self.store = RelayStore(root, stream_id, key)
        self.key = key
        self.stream_id = stream_id
        self.channel = FileChannel(control_dir, stream_id)
        self.status_file = status_file
        self.rss_file = rss_file
        self.stopping = threading.Event()

    def publish(self):
        last_rss = 0
        while not self.stopping.is_set():
            rss = memory_evidence()
            last_rss = max(last_rss, rss)
            if self.rss_file:
                with open(self.rss_file, "w", encoding="utf-8") as f:
                    f.write(str(last_rss))
            if self.status_file:
                state = dict(self.store.status(last_rss))
                with open(self.status_file, "w", encoding="utf-8") as f:
                    json.dump(state, f, sort_keys=True)
            time.sleep(0.02)

    def handle(self, message):
        cmd = message.get("cmd")
        if cmd == "append":
            return {"ok": True, "frames": self.store.append_events(message["events"])}
        if cmd == "seal":
            return {"ok": True, "seal": self.store.seal_epoch()}
        if cmd == "rotate":
            return {"ok": True, "epoch": self.store.rotate_epoch()}
        if cmd == "record":
            status, why = self.store.record_receipt(message["receipt"])
            return {"ok": status in ("recorded", "duplicate"), "status": status, "why": why}
        if cmd == "read":
            data = self.store.read_range(message["epoch"], message["start"], message["end"])
            return {
                "ok": True,
                "base64": base64.b64encode(data).decode("ascii"),
                "length": len(data),
            }
        if cmd == "record_view":
            return {"ok": True, "view": self.store.epoch_record(message["epoch"])}
        if cmd == "acked":
            return {"ok": True, "acked": self.store.acked_position(message["epoch"])}
        if cmd == "status":
            return {"ok": True, "status": self.store.status(memory_evidence())}
        if cmd == "credential":
            record = self.store.epoch_record(message["epoch"])
            if not record["sealed"]:
                return {"ok": False, "why": "epoch not sealed"}
            # The credential pins the sealed *body* end, which is exactly
            # the consumer's durable offset; the seal document follows it.
            return {
                "ok": True,
                "credential": contract.build_credential(
                    self.key,
                    stream_id=self.stream_id,
                    epoch=record["epoch"],
                    committed_count=record["count"],
                    offset=record["seal"]["start"],
                    last_id=record["last_id"],
                    chain=record["chain"],
                    holder=message["holder"],
                ),
            }
        if cmd == "archive_record":
            from .cutover import record_archive_digest

            receipt = record_archive_digest(
                self.store,
                message["epoch"],
                message["digest"],
                message["size"],
                path=message.get("path"),
                source=message.get("source", "relay"),
                holder=message.get("holder"),
            )
            return {"ok": True, "receipt": receipt}
        if cmd == "archive_write":
            from .cutover import archive_copy

            receipt = archive_copy(
                self.store,
                message["epoch"],
                message["path"],
                holder=message.get("holder"),
            )
            return {"ok": True, "receipt": receipt}
        if cmd == "archive_view":
            from .cutover import load_archive_receipt

            receipt = load_archive_receipt(self.store.root, message["epoch"], self.key)
            return {"ok": True, "receipt": receipt}
        if cmd == "quit":
            self.stopping.set()
            return {"ok": True}
        return {"ok": False, "why": f"unknown command {cmd!r}"}

    def serve(self):
        threading.Thread(target=self.publish, daemon=True).start()
        cursor = -1
        while not self.stopping.is_set():
            message = self.channel.pending(cursor)
            cursor = message["nonce"]
            try:
                reply = self.handle(message)
            except Exception as exc:
                reply = {"ok": False, "why": f"{type(exc).__name__}: {exc}"}
            self.channel.reply(reply, message["nonce"])


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--stream", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--control-dir", required=True)
    parser.add_argument("--status-file", default=None)
    parser.add_argument("--rss-file", default=None)
    parser.add_argument("--ready-file", default=None)
    args = parser.parse_args(argv)
    service = RelayService(
        args.root,
        args.stream,
        args.key.encode(),
        args.control_dir,
        status_file=args.status_file,
        rss_file=args.rss_file,
    )
    if args.ready_file:
        open(args.ready_file, "w").close()
    service.serve()


if __name__ == "__main__":
    main()
