"""Durable relay-side evidence for one logical stream.

Layout of a relay directory::

    manifest.json          stream identity + per-epoch metadata
    epoch-0000.bin         raw concatenated MessagePack documents
    epoch-0000.index.jsonl one line per appended document
    acks.json              receipts the relay has durably recorded
    seal-0000.json         copy of the seal the relay published

Every append reply is sent only after the segment bytes, the index lines and
the manifest are durable.  A crash may leave orphan segment bytes (truncated
on reopen) but never an acknowledged byte outside the manifest.
"""

import os

from . import contract
from .events import (
    ZERO_CHAIN,
    chain_step,
    digest_bytes,
    pack_event,
    pack_seal,
)
from .store import (
    EvidenceError,
    append_file_sync,
    append_line_sync,
    fsync_dir,
    read_json,
    read_json_lines,
    write_json,
)


class RelayStore:
    def __init__(self, root, stream_id, control_key):
        self.root = os.path.abspath(root)
        self.stream_id = stream_id
        self.control_key = control_key
        os.makedirs(self.root, exist_ok=True)
        self.manifest_path = os.path.join(self.root, "manifest.json")
        self.acks_path = os.path.join(self.root, "acks.json")
        self.manifest = read_json(
            self.manifest_path,
            default={
                "stream_id": stream_id,
                "current_epoch": 0,
                "epochs": [self._new_epoch_meta(0)],
            },
        )
        if self.manifest["stream_id"] != stream_id:
            raise EvidenceError(
                f"relay directory belongs to stream {self.manifest['stream_id']!r}, "
                f"not {stream_id!r}"
            )
        self.acks = read_json(self.acks_path, default={"receipts": {}})
        self.bytes_served = 0
        self._index_cache = {}
        self._load_index_cache()
        self._recover_open_epoch()
        self._persist_manifest()

    # ---------------------------------------------------------------- epochs
    def _segment_name(self, epoch):
        return f"epoch-{epoch:04d}.bin"

    def _index_name(self, epoch):
        return f"epoch-{epoch:04d}.index.jsonl"

    def _new_epoch_meta(self, epoch):
        return {
            "epoch": epoch,
            "segment": self._segment_name(epoch),
            "index": self._index_name(epoch),
            "count": 0,
            "size": 0,
            "last_id": None,
            "chain": ZERO_CHAIN.hex(),
            "sealed": False,
            "seal": None,
        }

    @property
    def current_epoch(self):
        return self.manifest["current_epoch"]

    def epoch_meta(self, epoch):
        for meta in self.manifest["epochs"]:
            if meta["epoch"] == epoch:
                return meta
        raise KeyError(f"unknown epoch {epoch}")

    def _load_index_cache(self):
        for meta in self.manifest["epochs"]:
            for row in read_json_lines(os.path.join(self.root, meta["index"])):
                if row.get("kind") == "event":
                    self._index_cache[(meta["epoch"], row["seq"])] = row

    def _recover_open_epoch(self):
        """Truncate segment bytes beyond the last durable manifest size."""
        meta = self.epoch_meta(self.current_epoch)
        segment = os.path.join(self.root, meta["segment"])
        if os.path.exists(segment):
            actual = os.path.getsize(segment)
            if actual > meta["size"]:
                with open(segment, "r+b") as f:
                    f.truncate(meta["size"])
                fsync_dir(self.root)
            elif actual < meta["size"]:
                raise EvidenceError(
                    f"segment {segment} is shorter than durable position "
                    f"({actual} < {meta['size']})"
                )
        else:
            if meta["size"]:
                raise EvidenceError(f"segment {segment} is missing")
            with open(segment, "wb"):
                pass

    def _persist_manifest(self):
        write_json(self.manifest_path, self.manifest)

    def _persist_acks(self):
        write_json(self.acks_path, self.acks)

    # ---------------------------------------------------------------- append
    def append_events(self, items):
        """Append ``[{"id": ..., "body": ...}, ...]`` and return frame facts."""
        meta = self.epoch_meta(self.current_epoch)
        if meta["sealed"]:
            raise EvidenceError("current epoch is sealed; rotate before appending")
        if not isinstance(items, list) or not items:
            raise ValueError("items must be a non-empty list")

        segment = os.path.join(self.root, meta["segment"])
        index = os.path.join(self.root, meta["index"])
        chain = bytes.fromhex(meta["chain"])
        start = meta["size"]
        results = []
        index_lines = []

        with open(segment, "ab") as segment_file:
            for item in items:
                event_id = item["id"]
                raw = pack_event(event_id, item.get("body"))
                seq = meta["count"]
                begin = start
                start += len(raw)
                chain = chain_step(chain, raw)
                digest = digest_bytes(raw)
                row = {
                    "seq": seq,
                    "id": event_id,
                    "start": begin,
                    "end": start,
                    "digest": digest,
                    "chain": chain.hex(),
                }
                results.append({"epoch": meta["epoch"], **row})
                index_lines.append({"kind": "event", **row})
                self._index_cache[(meta["epoch"], seq)] = {"kind": "event", **row}
                meta["count"] += 1
                meta["last_id"] = event_id
                segment_file.write(raw)
            segment_file.flush()
            os.fsync(segment_file.fileno())

        for line in index_lines:
            append_line_sync(index, line)
        meta["size"] = start
        meta["chain"] = chain.hex()
        self._persist_manifest()
        return results

    def seal_epoch(self, epoch=None):
        meta = self.epoch_meta(self.current_epoch if epoch is None else epoch)
        if meta["sealed"]:
            return meta["seal"]
        if meta["epoch"] != self.current_epoch:
            raise EvidenceError("only the current epoch can be sealed")
        raw = pack_seal(meta["count"], meta["last_id"], meta["chain"])
        segment = os.path.join(self.root, meta["segment"])
        index = os.path.join(self.root, meta["index"])
        start = meta["size"]
        append_file_sync(segment, raw)
        append_line_sync(
            index,
            {
                "kind": "seal",
                "seq": meta["count"],
                "start": start,
                "end": start + len(raw),
                "digest": digest_bytes(raw),
                "chain": meta["chain"],
            },
        )
        meta["size"] = start + len(raw)
        meta["sealed"] = True
        meta["seal"] = {
            "count": meta["count"],
            "last_id": meta["last_id"],
            "digest": meta["chain"],
            "start": start,
            "end": meta["size"],
        }
        self._persist_manifest()
        write_json(
            os.path.join(self.root, f"seal-{meta['epoch']:04d}.json"), meta["seal"]
        )
        return meta["seal"]

    def rotate_epoch(self):
        meta = self.epoch_meta(self.current_epoch)
        if not meta["sealed"]:
            raise EvidenceError("seal the current epoch before rotating")
        new_epoch = self.current_epoch + 1
        self.manifest["current_epoch"] = new_epoch
        self.manifest["epochs"].append(self._new_epoch_meta(new_epoch))
        self._persist_manifest()
        return new_epoch

    # ------------------------------------------------------------------ read
    def read_range(self, epoch, start, end):
        meta = self.epoch_meta(epoch)
        if start < 0 or end < start or end > meta["size"]:
            raise EvidenceError(
                f"read range {start}:{end} outside epoch {epoch} size {meta['size']}"
            )
        path = os.path.join(self.root, meta["segment"])
        with open(path, "rb") as f:
            f.seek(start)
            data = f.read(end - start)
        self.bytes_served += len(data)
        return data

    # ------------------------------------------------------------------- ack
    def record_receipt(self, receipt):
        ok, why = contract.verify_receipt(self.control_key, receipt)
        if not ok:
            return "bad_receipt", why
        if receipt["stream_id"] != self.stream_id:
            return "foreign_stream", (
                f"receipt belongs to {receipt['stream_id']!r}, not {self.stream_id!r}"
            )
        try:
            meta = self.epoch_meta(receipt["epoch"])
        except KeyError:
            return "bad_receipt", "unknown epoch"
        seq = receipt["seq"]
        if not isinstance(seq, int) or seq < 0 or seq >= meta["count"]:
            return "bad_receipt", "seq outside epoch"
        entry = self._index_cache.get((receipt["epoch"], seq))
        if entry is None:
            return "bad_receipt", "seq missing from index"
        expected = {
            "event_id": entry["id"],
            "digest": entry["digest"],
            "start": entry["start"],
            "end": entry["end"],
            "chain": entry["chain"],
        }
        for field, value in expected.items():
            if receipt.get(field) != value:
                return "bad_receipt", f"receipt {field} disagrees with relay index"
        key = receipt["key"]
        if key in self.acks["receipts"]:
            stored = self.acks["receipts"][key]
            if stored.get("digest") != receipt.get("digest"):
                return "conflict", "same receipt key with a different body"
            return "duplicate", "receipt already recorded"
        self.acks["receipts"][key] = receipt
        self._persist_acks()
        return "recorded", "durably recorded"

    def acked_position(self, epoch):
        meta = self.epoch_meta(epoch)
        receipts = self.acks["receipts"]
        count = 0
        offset = 0
        for seq in range(meta["count"]):
            key = contract.receipt_identity(self.stream_id, epoch, seq)
            if key not in receipts:
                break
            entry = self._index_cache.get((epoch, seq))
            if entry is None:
                raise EvidenceError(f"acked seq {seq} missing from relay index")
            count += 1
            offset = entry["end"]
        return {"count": count, "offset": offset}

    # ---------------------------------------------------------------- status
    def status(self, memory=None):
        epochs = []
        for meta in self.manifest["epochs"]:
            entry = dict(meta)
            entry["acked"] = self.acked_position(meta["epoch"])
            epochs.append(entry)
        return {
            "stream_id": self.stream_id,
            "current_epoch": self.current_epoch,
            "epochs": epochs,
            "bytes_served": self.bytes_served,
            "receipt_count": len(self.acks["receipts"]),
            "memory": memory,
        }

    def epoch_record(self, epoch):
        meta = self.epoch_meta(epoch)
        record = {
            "stream_id": self.stream_id,
            "epoch": meta["epoch"],
            "count": meta["count"],
            "size": meta["size"],
            "last_id": meta["last_id"],
            "chain": meta["chain"],
            "sealed": meta["sealed"],
            "seal": meta["seal"],
        }
        return contract.sign_record(self.control_key, record)

    def segment_size(self, epoch):
        return self.epoch_meta(epoch)["size"]

    def receipt_keys(self):
        return sorted(self.acks["receipts"])
