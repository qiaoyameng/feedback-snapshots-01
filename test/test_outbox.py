import time
import tracemalloc

import pytest

from outbox import (
    CLEAN,
    PACK_POLLUTION,
    SHORT_WRITE,
    AppendOnlyJournal,
    BufferedSender,
    PackFailure,
    Pump,
    PumpChannel,
    Receiver,
    classify_failure,
    diagnose_buffer,
    framing,
    reconcile,
    repack_stream,
    resolve_pending,
)

RECORDS = [
    {"id": 1, "kind": "order", "tags": {"b": 2, "a": 1}, "note": "保序"},
    {"id": 2, "kind": "payment", "amount": 1999, "ok": True},
    {"id": 3, "kind": "refund", "items": [1, 2, 3], "blob": b"\x00\x01"},
]


def make_records(n, size=120):
    pad = "x" * size
    return [{"id": i, "pad": pad, "nested": {"k": i, "z": [i]}} for i in range(n)]


class NormalChannel:
    def __init__(self, store=True):
        self.store = store
        self.data = bytearray()
        self.bytes_written = 0

    def write(self, chunk):
        if self.store:
            self.data += chunk
        self.bytes_written += len(chunk)
        return len(chunk)


class DeadChannel:
    def write(self, chunk):
        raise ConnectionError("channel lost")


class ShortThenDeadChannel:
    """Accepts exactly `limit` bytes in total, then dies."""

    def __init__(self, limit):
        self.limit = limit
        self.data = bytearray()

    def write(self, chunk):
        room = self.limit - len(self.data)
        if room <= 0:
            raise ConnectionError("channel lost mid-record")
        take = min(room, len(chunk))
        self.data += chunk[:take]
        return take


# --- differential repack (对拍) -------------------------------------------


def test_buffer_matches_differential_repack(tmp_path):
    journal = AppendOnlyJournal(tmp_path / "sender.jsonl")
    sender = BufferedSender(journal)
    for record in RECORDS:
        sender.pack_record(record)
    expected = repack_stream(list(enumerate(RECORDS)))
    assert sender.buf.image() == expected


def test_pack_failure_keeps_previous_records(tmp_path):
    journal = AppendOnlyJournal(tmp_path / "sender.jsonl")
    sender = BufferedSender(journal)
    sender.pack_record(RECORDS[0])
    sender.pack_record(RECORDS[1])
    with pytest.raises(PackFailure):
        sender.pack_record({"bad": object()})
    # the two committed records survived the third record's pack failure
    assert sender.buf.image() == repack_stream([(0, RECORDS[0]), (1, RECORDS[1])])
    events = journal.read_all()
    diagnosis = diagnose_buffer(sender.buf.image(), sender.buf.slots, list(enumerate(RECORDS[:2])))
    assert diagnosis.status == CLEAN
    assert classify_failure(events, sender.buf.image(), []).kind == CLEAN


def test_pack_pollution_detected_and_truncated(tmp_path):
    # legacy writer packed directly into the shared buffer and died mid-frame
    good = repack_stream([(0, RECORDS[0]), (1, RECORDS[1])])
    partial = framing.encode_frame(2, b"payload-of-record-3")[:11]
    image = good + partial
    journal = AppendOnlyJournal(tmp_path / "sender.jsonl")
    sender = BufferedSender(journal)
    sender.pack_record(RECORDS[0])
    sender.pack_record(RECORDS[1])
    journal.append(kind="pack_error", seq=2, committed=len(good), error="boom")
    events = journal.read_all()

    diagnosis = diagnose_buffer(image, sender.buf.slots, [(0, RECORDS[0]), (1, RECORDS[1])])
    assert diagnosis.status == PACK_POLLUTION
    assert diagnosis.polluted_tail == partial
    assert diagnosis.action == "truncate_to_committed"
    assert image[: diagnosis.committed] == good

    classification = classify_failure(events, image, [])
    assert classification.kind == PACK_POLLUTION
    assert classification.evidence["failed_seq"] == 2


# --- short write and per-record recovery -----------------------------------


def test_short_write_classified_and_recovered_per_record(tmp_path):
    sender_journal = AppendOnlyJournal(tmp_path / "sender.jsonl")
    receiver_journal = AppendOnlyJournal(tmp_path / "receiver.jsonl")
    applied = []
    receiver = Receiver(receiver_journal, applied.append)

    sender = BufferedSender(sender_journal)
    for record in RECORDS:
        sender.pack_record(record)
    full = sender.buf.image()
    # writer dies in the middle of the second record (seq=1)
    slot1 = sender.buf.slots[1]
    cut = slot1.offset + slot1.length // 2
    channel = ShortThenDeadChannel(cut)
    sender.flush(channel)  # short write stops inside record seq=1
    with pytest.raises(ConnectionError):
        sender.flush(channel)  # transport now reports the failure
    receiver.feed(bytes(channel.data))

    assert applied == [RECORDS[0]]  # only the first record is a business fact

    classification = classify_failure(sender_journal.read_all(), full, receiver_journal.read_all())
    assert classification.kind == SHORT_WRITE
    assert classification.evidence["mid_frame"] is True
    assert classification.evidence["receiver_prefix_ok"] is True

    plan = reconcile(sender_journal.read_all(), receiver_journal.read_all())
    assert plan.done == [0]  # real ledger from the receiver, not the error type
    assert plan.resume == [1, 2]  # only the missing records, never the batch
    assert not plan.resends_whole_batch

    # resume: receiver already has a partial frame-1 stream, so restart the
    # stream from the last applied record boundary on a fresh connection
    recovery_bytes = sender.buf.frames_for(plan.resume)
    assert recovery_bytes == full[slot1.offset :]
    receiver2_journal = AppendOnlyJournal(tmp_path / "receiver2.jsonl")
    applied2 = []
    receiver2 = Receiver(receiver2_journal, applied2.append)
    receiver2.feed(recovery_bytes)
    assert applied2 == RECORDS[1:]


def test_lost_ack_does_not_duplicate_business_facts(tmp_path):
    sender_journal = AppendOnlyJournal(tmp_path / "sender.jsonl")
    receiver_journal = AppendOnlyJournal(tmp_path / "receiver.jsonl")
    applied = []
    receiver = Receiver(receiver_journal, applied.append)

    sender = BufferedSender(sender_journal)
    for record in RECORDS:
        sender.pack_record(record)
    channel = NormalChannel()
    sender.flush(channel)
    receiver.feed(bytes(channel.data))
    assert applied == RECORDS
    # the ack for record 0 (and 1) never reached the sender: sender journal
    # shows sent-but-unacked, receiver journal shows applied
    plan = reconcile(sender_journal.read_all(), receiver_journal.read_all())
    assert plan.done == [0, 1, 2]
    assert plan.resume == []
    assert plan.pending_verify == []

    # even if a misguided retry resends record 0, the receiver ignores it
    receiver.feed(sender.buf.frames_for([0]))
    assert applied == RECORDS
    kinds = [e["kind"] for e in receiver_journal.read_all()]
    assert "dup_ignored" in kinds


def test_pending_verify_resolved_against_receiver_journal(tmp_path):
    sender_journal = AppendOnlyJournal(tmp_path / "sender.jsonl")
    receiver_journal = AppendOnlyJournal(tmp_path / "receiver.jsonl")

    sender = BufferedSender(sender_journal)
    for record in RECORDS:
        sender.pack_record(record)
    channel = NormalChannel()
    sender.flush(channel)
    # receiver persisted the bytes but crashed before journaling `applied`
    receiver_journal.append(kind="rx_bytes", stream_upto=len(channel.data))

    plan = reconcile(sender_journal.read_all(), receiver_journal.read_all())
    assert plan.done == []
    assert plan.pending_verify == [0, 1, 2]  # delivered but unaccounted: ask
    assert plan.resume == []

    # receiver recovers; its journal now shows record 0 was in fact applied
    fresh = receiver_journal.read_all() + [{"kind": "applied", "seq": 0, "offset": 0}]
    resolve_pending(plan, fresh)
    assert plan.done == [0]
    assert plan.pending_verify == [1, 2]


# --- stress: healthy channel next to a lost one ----------------------------


def drive(pump, pump_channels, record, duration):
    deadline = time.monotonic() + duration
    while time.monotonic() < deadline:
        for pc in pump_channels:
            for _ in range(16):
                pc.submit(record)
        pump.run_once()


@pytest.mark.parametrize("duration", [0.6])
def test_mixed_channels_throughput_and_memory(tmp_path, duration):
    record = make_records(1)[0]
    mem_limit = 1 << 20

    # mixed: healthy channel plus a lost one, both with heavy incoming load
    mixed_journal = AppendOnlyJournal(tmp_path / "mixed.jsonl")
    mixed_pump = Pump(mixed_journal)
    normal = PumpChannel("normal", NormalChannel(store=False), mixed_journal, mem_limit)
    dead = PumpChannel(
        "dead",
        DeadChannel(),
        mixed_journal,
        mem_limit,
        spool_path=tmp_path / "dead.spool",
        spool_limit=2 << 20,
    )
    mixed_pump.add_channel(normal)
    mixed_pump.add_channel(dead)

    tracemalloc.start()
    try:
        drive(mixed_pump, [normal, dead], record, duration)
        # diagnostics run inside the measured window
        reconcile(mixed_journal.read_all(), [])
        classify_failure(mixed_journal.read_all(), b"", [])
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    # diagnostics + backlog control add at most 48 MiB of peak memory
    assert peak <= 48 * 1024 * 1024

    # throughput comparison without instrumentation overhead; best of 3
    # paired rounds to tolerate scheduler noise
    def throughput_pair(tag):
        solo_journal = AppendOnlyJournal(tmp_path / ("solo_%s.jsonl" % tag))
        solo_pump = Pump(solo_journal)
        solo_ch = PumpChannel("normal", NormalChannel(store=False), solo_journal, mem_limit)
        solo_pump.add_channel(solo_ch)
        drive(solo_pump, [solo_ch], record, duration)

        mixed_journal = AppendOnlyJournal(tmp_path / ("mixed_%s.jsonl" % tag))
        mixed_pump = Pump(mixed_journal)
        normal_ch = PumpChannel("normal", NormalChannel(store=False), mixed_journal, mem_limit)
        dead_ch = PumpChannel(
            "dead",
            DeadChannel(),
            mixed_journal,
            mem_limit,
            spool_path=tmp_path / ("dead_%s.spool" % tag),
            spool_limit=2 << 20,
        )
        mixed_pump.add_channel(normal_ch)
        mixed_pump.add_channel(dead_ch)
        drive(mixed_pump, [normal_ch, dead_ch], record, duration)
        return solo_ch, normal_ch, dead_ch, mixed_pump

    ratios = []
    solo2 = normal2 = dead2 = mixed2_pump = None
    for tag in ("r1", "r2", "r3"):
        solo2, normal2, dead2, mixed2_pump = throughput_pair(tag)
        ratios.append(normal2.delivered / solo2.delivered)

    # healthy channel keeps at least 80% of its solo throughput
    assert max(ratios) >= 0.8
    # backlog control engaged on the lost channel: bounded, accounted drops
    assert dead2.dropped > 0
    assert dead2.backlog.mem_bytes <= mem_limit + 1024

    # recovery after reconnect: only the queued records go out, each once
    dead2.channel = NormalChannel()
    dead2.next_retry = 0.0
    deadline = time.monotonic() + 5.0
    while dead2.pending and time.monotonic() < deadline:
        mixed2_pump.run_once()
    assert dead2.pending == 0
    kept = dead2.seq - dead2.dropped
    received_seqs = []
    decoder = framing.FrameDecoder()
    decoder.feed(bytes(dead2.channel.data))
    while True:
        frame = decoder.next_frame()
        if frame is None:
            break
        received_seqs.append(frame[1])
    # exactly the surviving queue per the drop ledger, in order, no replay
    dropped = set()
    for first, last in dead2.drop_ranges:
        dropped.update(range(first, last + 1))
    assert len(dropped) == dead2.dropped
    assert received_seqs == [s for s in range(dead2.seq) if s not in dropped]
    assert len(received_seqs) == kept
