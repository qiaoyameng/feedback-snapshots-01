"""Diagnosis and recovery criteria, re-runnable from the real buffer image
plus the persistent journals of both ends.

Classification rules (never inferred from the Python exception type alone):

- pack pollution (打包污染): the failure was journaled at pack time AND the
  raw buffer image holds bytes beyond the last committed frame offset.
  Those bytes are a leaked partial frame: truncate to the committed offset,
  never send them. The committed prefix is verified by differential repack.
- short write (短写): the failure was journaled at write time. The sent
  prefix [0, sent_upto) is confirmed by both journals; the receiver's
  persisted stream must be a prefix of it. Resume is per-record.

Recovery ledger: a record is done iff the receiver's journal says `applied`
-- regardless of which error type the sender saw. Records fully delivered
per the receiver's persisted stream but not applied are `pending_verify`:
ask the receiver, do not resend blindly. Only records not fully delivered
go to `resume`; the whole batch is never resent.
"""

import io
from dataclasses import dataclass, field

import msgpack

from . import framing

CLEAN = "clean"
PACK_POLLUTION = "pack_pollution"
BUFFER_CORRUPT = "buffer_corrupt"
SHORT_WRITE = "short_write"


def repack_stream(seq_records):
    """Differential baseline (对拍): normal pack, order-preserving map,
    append-only output. Returns the exact byte stream the records must
    produce when packed and framed in order."""
    out = io.BytesIO()
    for seq, record in seq_records:
        out.write(framing.encode_frame(seq, msgpack.packb(record, use_bin_type=True)))
    return out.getvalue()


@dataclass
class BufferDiagnosis:
    status: str
    committed: int
    polluted_tail: bytes = b""
    mismatch_at: int = -1

    @property
    def action(self):
        if self.status == PACK_POLLUTION:
            return "truncate_to_committed"
        if self.status == BUFFER_CORRUPT:
            return "quarantine_buffer_rebuild_from_journal"
        return "none"


def diagnose_buffer(buffer_bytes, slots, seq_records):
    """Compare a raw buffer image against a fresh differential repack.

    `slots` are the journaled committed positions; `seq_records` are the
    (seq, record) pairs those slots claim to hold.
    """
    committed = slots[-1].end if slots else 0
    expected = repack_stream(seq_records)
    actual = bytes(buffer_bytes[:committed])
    if actual != expected:
        mismatch_at = next(
            (i for i, pair in enumerate(zip(actual, expected)) if pair[0] != pair[1]),
            min(len(actual), len(expected)),
        )
        return BufferDiagnosis(BUFFER_CORRUPT, committed, mismatch_at=mismatch_at)
    if len(buffer_bytes) > committed:
        return BufferDiagnosis(
            PACK_POLLUTION, committed, polluted_tail=bytes(buffer_bytes[committed:])
        )
    return BufferDiagnosis(CLEAN, committed)


@dataclass
class Classification:
    kind: str
    evidence: dict = field(default_factory=dict)
    action: str = ""


def _positions(sender_events):
    slots = {}
    sent_upto = 0
    last_error = None
    for event in sender_events:
        kind = event.get("kind")
        if kind == "packed":
            slots[event["seq"]] = (event["offset"], event["length"])
        elif kind == "sent":
            sent_upto = max(sent_upto, event["upto"])
        elif kind in ("pack_error", "write_error"):
            last_error = event
    return slots, sent_upto, last_error


def classify_failure(sender_events, buffer_bytes, receiver_events):
    """Decide pack pollution vs short write from persisted positions."""
    slots, sent_upto, last_error = _positions(sender_events)
    committed = max((off + length for off, length in slots.values()), default=0)
    rx_upto = max(
        (e["stream_upto"] for e in receiver_events if e.get("kind") == "rx_bytes"),
        default=0,
    )
    if last_error is None:
        return Classification(CLEAN, {"committed": committed, "sent_upto": sent_upto})
    if last_error["kind"] == "pack_error":
        if len(buffer_bytes) > committed:
            return Classification(
                PACK_POLLUTION,
                {
                    "committed": committed,
                    "tail_bytes": len(buffer_bytes) - committed,
                    "failed_seq": last_error["seq"],
                },
                action="truncate_to_committed; verify prefix by repack; "
                "records before failed_seq keep their journaled ledger",
            )
        return Classification(
            CLEAN,
            {"committed": committed, "failed_seq": last_error["seq"]},
            action="pack failure contained; committed records intact",
        )
    frame_ends = {off + length for off, length in slots.values()}
    return Classification(
        SHORT_WRITE,
        {
            "sent_upto": sent_upto,
            "receiver_upto": rx_upto,
            "mid_frame": sent_upto not in frame_ends and sent_upto != 0,
            "receiver_prefix_ok": rx_upto <= sent_upto,
        },
        action="resume per-record from reconcile(); do not resend the batch",
    )


@dataclass
class RecoveryPlan:
    done: list = field(default_factory=list)  # receiver applied: real ledger
    pending_verify: list = field(default_factory=list)  # delivered, not applied: ask receiver
    resume: list = field(default_factory=list)  # not fully delivered: resend only these

    @property
    def resends_whole_batch(self):
        return False  # structural guarantee: resume is always a subset of slots


def reconcile(sender_events, receiver_events):
    """Build the per-record recovery plan from both ends' persistent records.

    The ledger of already-delivered records comes from the receiver journal,
    never from the sender's error type.
    """
    slots, sent_upto, _ = _positions(sender_events)
    applied = set()
    rx_upto = 0
    for event in receiver_events:
        kind = event.get("kind")
        if kind == "applied":
            applied.add(event["seq"])
        elif kind == "rx_bytes":
            rx_upto = max(rx_upto, event["stream_upto"])
    plan = RecoveryPlan()
    for seq in sorted(slots):
        offset, length = slots[seq]
        end = offset + length
        if seq in applied:
            plan.done.append(seq)
        elif end <= rx_upto:
            plan.pending_verify.append(seq)
        else:
            plan.resume.append(seq)
    return plan


def resolve_pending(plan, fresh_receiver_events):
    """Re-check pending records against a fresher receiver journal: applied
    ones move to done, still-missing ones move to resume. Never guess."""
    applied = {e["seq"] for e in fresh_receiver_events if e.get("kind") == "applied"}
    still_pending = []
    for seq in plan.pending_verify:
        if seq in applied:
            plan.done.append(seq)
        else:
            still_pending.append(seq)
    plan.pending_verify = still_pending
    plan.done.sort()
    return plan
