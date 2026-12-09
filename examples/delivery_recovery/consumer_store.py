"""Durable consumer-side evidence and the takeover protocol.

Authoritative position is ``(epoch, committed_count, offset, chain)`` plus the
undecoded tail, all in one atomically replaced ``state.json``.  Keeping the
tail in the same file as the position removes the crash window in which an
offset advances while the tail on disk still starts somewhere else.

A receipt line is journaled and fsynced *before* the state commit.  Journal
lines for sequences beyond the committed count are uncommitted guesses and are
dropped on reopen.
"""

import base64
import os
import threading

from . import contract
from .events import (
    ZERO_CHAIN,
    chain_hex,
    chain_step,
    digest_bytes,
    is_seal,
    unpack_document,
)
from .framing import FrameError, frame_length
from .store import (
    EvidenceError,
    append_file_sync,
    read_json,
    read_json_lines,
    write_json,
)

MAX_TAIL_BYTES = 8 * 1024 * 1024


def _event_id(document):
    if not isinstance(document, dict) or "id" not in document:
        raise FrameError("document is not an event")
    return document["id"]


def _initial_state(stream_id, holder):
    return {
        "stream_id": stream_id,
        "holder": holder,
        "epoch": 0,
        "committed_count": 0,
        "offset": 0,
        "last_id": None,
        "chain": ZERO_CHAIN.hex(),
        "closed": False,
        "seal_count": None,
        "seal_chain": None,
        "delivered_seq": 0,
        "generation": 0,
        "tail_start": 0,
        "tail_b64": "",
    }


class ConsumerStore:
    def __init__(self, root, stream_id, control_key, holder):
        self.root = os.path.abspath(root)
        self.stream_id = stream_id
        self.control_key = control_key
        self.holder = holder
        os.makedirs(self.root, exist_ok=True)
        self.state_path = os.path.join(self.root, "state.json")
        self.receipts_path = os.path.join(self.root, "receipts.jsonl")
        self.state = read_json(
            self.state_path, default=_initial_state(stream_id, holder)
        )
        if self.state["stream_id"] != stream_id:
            raise EvidenceError(
                f"consumer directory belongs to stream {self.state['stream_id']!r}, "
                f"not {stream_id!r}"
            )
        for key, value in _initial_state(stream_id, holder).items():
            self.state.setdefault(key, value)
        self._tail = bytearray(base64.b64decode(self.state["tail_b64"]))
        # The tail must always begin exactly at the committed offset.
        if self.state["tail_start"] != self.state["offset"]:
            delta = self.state["offset"] - self.state["tail_start"]
            if delta < 0 or delta > len(self._tail):
                raise EvidenceError("tail does not align with the durable offset")
            del self._tail[:delta]
            self.state["tail_start"] = self.state["offset"]
            self.state["tail_b64"] = base64.b64encode(self._tail).decode()
            write_json(self.state_path, self.state)
        self._repair_journal()
        self.bytes_read = 0
        self.lock = threading.Lock()

    def _repair_journal(self):
        """Drop orphan and duplicate receipt lines, per epoch.

        Older epochs are closed: every line for them is already committed.  The
        current epoch may have orphan lines from a crash before its state
        commit; those are identified by ``seq`` against the durable count.
        """
        lines = read_json_lines(self.receipts_path)
        keep = []
        seen = set()
        broken = False
        for line in lines:
            receipt = line.get("receipt", {})
            epoch = receipt.get("epoch", line.get("epoch"))
            seq = line.get("seq", -1)
            if seq < 0 or epoch is None:
                broken = True
                continue
            key = (epoch, seq)
            if epoch == self.state["epoch"] and seq >= self.state["committed_count"]:
                broken = True
                continue
            if key in seen:
                broken = True
                continue
            seen.add(key)
            keep.append(line)
        if broken:
            with open(self.receipts_path, "wb"):
                pass
            for line in keep:
                append_file_sync(
                    self.receipts_path,
                    (contract.canonical_receipt_json(line) + "\n").encode(),
                )

    def _persist(self):
        self.state["tail_b64"] = base64.b64encode(self._tail).decode()
        self.state["tail_start"] = self.state["offset"]
        write_json(self.state_path, self.state)

    @property
    def offset(self):
        return self.state["offset"]

    @property
    def committed_count(self):
        return self.state["committed_count"]

    # --------------------------------------------------------------- receipts
    def _journal_receipt(self, receipt):
        line = contract.canonical_receipt_json(
            {"epoch": receipt["epoch"], "seq": receipt["seq"], "receipt": receipt}
        )
        append_file_sync(self.receipts_path, (line + "\n").encode("utf-8"))

    def journal_receipts(self):
        return [line["receipt"] for line in read_json_lines(self.receipts_path)]

    def undelivered_receipts(self):
        """Receipts of the current epoch that this consumer still owes the relay."""
        return [
            receipt
            for receipt in self.journal_receipts()
            if receipt["epoch"] == self.state["epoch"]
            and receipt["seq"] >= self.state["delivered_seq"]
        ]

    def flush_receipts(self, notify):
        with self.lock:
            return self._flush_receipts_locked(notify)

    def _flush_receipts_locked(self, notify):
        delivered = self.state["delivered_seq"]
        for receipt in self.undelivered_receipts():
            if receipt["seq"] >= self.state["committed_count"]:
                continue
            try:
                notify(receipt)
            except ConnectionError:
                if delivered != self.state["delivered_seq"]:
                    self.state["delivered_seq"] = delivered
                    self._persist()
                return False
            delivered = max(delivered, receipt["seq"] + 1)
        if delivered != self.state["delivered_seq"]:
            self.state["delivered_seq"] = delivered
            self._persist()
        return True

    def _build_receipt(self, epoch, seq, event_id, raw, start, end, chain):
        return contract.build_receipt(
            self.control_key,
            stream_id=self.stream_id,
            epoch=epoch,
            seq=seq,
            event_id=event_id,
            digest=digest_bytes(raw),
            start=start,
            end=end,
            chain=chain_hex(chain),
            holder=self.state["holder"],
            mirror_offset=start,
            mirror_length=end - start,
        )

    # ------------------------------------------------------------------ apply
    def apply_bytes(self, epoch, data, *, start=None, notify=None):
        """Consume bytes offered by the relay; return newly committed events.

        ``start`` is the absolute stream offset of the first offered byte.  It
        defaults to the end of everything already offered.  Bytes that begin
        before the committed offset are already delivered and are dropped
        without decoding; a gap ahead of the offered cursor is an error.  This
        is what makes a local retransmission idempotent: replaying a committed
        range can never mint a new event or receipt.
        """
        with self.lock:
            if epoch != self.state["epoch"]:
                raise EvidenceError(
                    f"consumer is on epoch {self.state['epoch']}, got {epoch}"
                )
            offered = self.state["offset"] + len(self._tail)
            if start is None:
                start = offered
            if start > offered:
                raise EvidenceError(
                    f"gap: bytes start at {start}, consumer has offered up to {offered}"
                )
            if start < self.state["offset"]:
                skip = self.state["offset"] - start
                data = data[skip:]
                start += skip
            if start < offered:
                skip = offered - start
                data = data[skip:]
            self._tail.extend(data)
            if len(self._tail) > MAX_TAIL_BYTES:
                raise FrameError(
                    f"document larger than {MAX_TAIL_BYTES} bytes; refusing to buffer"
                )
            self.bytes_read += len(data)
            committed = self._drain(epoch, notify)
            return committed

    def _drain(self, epoch, notify):
        committed = []
        while True:
            offset = self.state["offset"]
            buf = bytes(self._tail)
            length = frame_length(buf)
            if length is None:
                break
            if length > MAX_TAIL_BYTES:
                raise FrameError(f"document larger than {MAX_TAIL_BYTES} bytes")
            raw = buf[:length]
            try:
                document = unpack_document(raw)
            except ValueError as exc:
                raise FrameError(
                    f"consumer cannot decode document at {offset}: {exc}"
                ) from exc
            if is_seal(document):
                self._apply_seal(document, offset)
                break
            event_id = _event_id(document)
            seq = self.state["committed_count"]
            end = offset + length
            new_chain = chain_step(bytes.fromhex(self.state["chain"]), raw)
            receipt = self._build_receipt(epoch, seq, event_id, raw, offset, end, new_chain)
            self._journal_receipt(receipt)
            del self._tail[:length]
            self.state.update(
                {
                    "committed_count": seq + 1,
                    "offset": end,
                    "last_id": event_id,
                    "chain": chain_hex(new_chain),
                }
            )
            committed.append(
                {
                    "seq": seq,
                    "id": event_id,
                    "start": offset,
                    "end": end,
                    "chain": receipt["chain"],
                    "receipt": receipt,
                }
            )
        self._persist()
        if notify is not None and committed:
            self._flush_receipts_locked(notify)
        return committed

    def _apply_seal(self, document, offset):
        if document.get("count") != self.state["committed_count"]:
            raise EvidenceError(
                "seal count disagrees with consumer committed count "
                f"({document.get('count')} != {self.state['committed_count']})"
            )
        if document.get("last_id") != self.state["last_id"]:
            raise EvidenceError("seal last_id disagrees with consumer evidence")
        if document.get("digest") != self.state["chain"]:
            raise EvidenceError("seal digest disagrees with consumer evidence")
        overread = len(self._tail)
        self._tail.clear()
        self.state.update(
            {
                "closed": True,
                "seal_count": document["count"],
                "seal_chain": document["digest"],
                "overread_bytes": overread,
                "seal_offset": offset,
            }
        )

    def close_if_sealed(self, record):
        """Apply an authenticated relay seal without needing its bytes.

        An unauthenticated "sealed" claim is exactly how a half-sent next
        document would be mistaken for a confirmed end.
        """
        ok, why = contract.verify_record(self.control_key, record)
        if not ok:
            return False
        if not record["sealed"] or self.state["closed"]:
            return False
        seal = record.get("seal") or {}
        if seal.get("start") != self.state["offset"]:
            return False
        if record["count"] != self.state["committed_count"]:
            return False
        if record["chain"] != self.state["chain"] or record["last_id"] != self.state["last_id"]:
            return False
        self._tail.clear()
        self.state.update(
            {
                "closed": True,
                "seal_count": record["count"],
                "seal_chain": record["chain"],
                "seal_offset": seal.get("start"),
                "overread_bytes": 0,
            }
        )
        self._persist()
        return True

    # ---------------------------------------------------------------- views
    def view(self):
        return contract.ConsumerView(
            stream_id=self.stream_id,
            epoch=self.state["epoch"],
            committed_count=self.state["committed_count"],
            offset=self.state["offset"],
            last_id=self.state["last_id"],
            chain=self.state["chain"],
            pending_bytes=len(self._tail),
        )

    def resume_plan(self, record):
        ok, why = contract.verify_record(self.control_key, record)
        if not ok:
            raise EvidenceError(why)
        view = self.view()
        seal = record.get("seal") or {}
        rview = contract.RecordView(
            stream_id=record["stream_id"],
            epoch=record["epoch"],
            count=record["count"],
            size=record["size"],
            last_id=record["last_id"],
            chain=record["chain"],
            sealed=record["sealed"],
            seal_start=seal.get("start"),
        )
        status, awaiting, discard = contract.classify_tail(rview, view, view.pending_bytes)
        plan = {
            "status": status,
            "awaiting_next_segment": awaiting,
            "discard_pending": discard,
            "next_read": contract.next_read(view, rview),
            "committed_count": view.committed_count,
            "offset": view.offset,
            "pending_bytes": view.pending_bytes,
            "last_id": view.last_id,
        }
        if discard:
            self._tail.clear()
            self.state.update(
                {
                    "closed": True,
                    "seal_count": rview.count,
                    "seal_chain": rview.chain,
                    "seal_offset": view.offset,
                }
            )
            self._persist()
            plan["discarded_pending_bytes"] = view.pending_bytes
        return plan

    # --------------------------------------------------------------- takeover
    def acquire(self, credential):
        ok, why = contract.verify_credential(self.control_key, credential)
        if not ok:
            return False, why
        if credential["stream_id"] != self.stream_id:
            return False, "credential is for another stream"
        if credential["epoch"] != self.state["epoch"]:
            return False, "credential is for another epoch"
        if (
            credential["committed_count"] != self.state["committed_count"]
            or credential["offset"] != self.state["offset"]
            or credential["last_id"] != self.state["last_id"]
            or credential["chain"] != self.state["chain"]
        ):
            return False, "credential does not match local durable state"
        if not self.state.get("closed"):
            return False, "epoch is not closed; takeover refused"
        self.state["holder"] = credential["holder"]
        self.state["generation"] = self.state.get("generation", 0) + 1
        self._persist()
        return True, "took over as " + credential["holder"]
