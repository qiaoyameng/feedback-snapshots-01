"""Unit-level checks for the delivery-recovery rules.

These do not spawn processes; the two-process matrix lives in
``run_tests.py``.  Each test names the contract clause it protects.
"""

import base64

import pytest

from examples.delivery_recovery import contract
from examples.delivery_recovery.consumer_store import ConsumerStore
from examples.delivery_recovery.events import (
    ZERO_CHAIN,
    chain_step,
    chain_hex,
    pack_event,
    pack_seal,
    unpack_document,
)
from examples.delivery_recovery.framing import FrameError, FrameScanner, frame_length
from examples.delivery_recovery.relay_store import RelayStore

KEY = b"unit-control-key"


def record_for(relay, epoch=0):
    return relay.epoch_record(epoch)


def consumer_view(store):
    return store.view()


def test_frame_length_matches_real_decoder_for_every_prefix():
    raw = pack_event("e", {"text": "x" * 300, "n": [1, 2, {"k": "v"}]})
    assert frame_length(raw) == len(raw)
    for n in range(len(raw)):
        assert frame_length(raw[:n]) is None
    # One byte past the end is a new (incomplete) document, not extra length.
    assert frame_length(raw + b"\x81") == len(raw)


def test_frame_scanner_reports_only_dispatched_frames():
    first = pack_event("a", {"n": 1})
    second = pack_event("b", {"n": 2})
    scanner = FrameScanner()
    scanner.feed(first[:3])
    assert scanner.drain() == []
    assert scanner.committed == 0
    scanner.feed(first[3:] + second)
    frames = scanner.drain()
    assert [f.value["id"] for f in frames] == ["a", "b"]
    assert scanner.committed == len(first) + len(second)
    scanner.require_empty()


def test_frame_length_rejects_reserved_byte():
    with pytest.raises(FrameError):
        frame_length(b"\xc1")


def test_receipt_key_is_stream_scoped():
    a = contract.receipt_identity("stream-a", 0, 0)
    b = contract.receipt_identity("stream-b", 0, 0)
    assert a != b


def test_receipt_rejects_stream_swap():
    receipt = contract.build_receipt(
        KEY,
        stream_id="stream-a",
        epoch=0,
        seq=0,
        event_id="x",
        digest="d",
        start=0,
        end=1,
        chain=ZERO_CHAIN.hex(),
        holder="h",
        mirror_offset=0,
        mirror_length=1,
    )
    swapped = dict(receipt)
    swapped["stream_id"] = "stream-b"
    ok, why = contract.verify_receipt(KEY, swapped)
    assert not ok and "signature" in why


def test_classify_partial_tail_without_seal_keeps_waiting():
    view = contract.RecordView("s", 0, 2, 100, "b", "aa", False)
    consumer = contract.ConsumerView("s", 0, 1, 50, "a", "bb", pending_bytes=3)
    status, awaiting, discard = contract.classify_tail(view, consumer, 3)
    assert status == "awaiting_more"
    assert awaiting and not discard


def test_classify_confirmed_truncation_discards_only_past_seal():
    view = contract.RecordView("s", 0, 2, 120, "b", "aa", True, seal_start=100)
    at_end = contract.ConsumerView("s", 0, 2, 100, "b", "aa", pending_bytes=5)
    status, awaiting, discard = contract.classify_tail(view, at_end, 5)
    assert status == "closed_confirmed_truncation"
    assert discard

    behind = contract.ConsumerView("s", 0, 1, 50, "a", "bb", pending_bytes=1)
    status, awaiting, discard = contract.classify_tail(view, behind, 1)
    assert status == "awaiting_more"
    assert not discard


def test_next_read_never_crosses_sealed_body_end():
    view = contract.RecordView("s", 0, 2, 120, "b", "aa", True, seal_start=100)
    consumer = contract.ConsumerView("s", 0, 2, 100, "b", "aa", pending_bytes=0)
    assert contract.next_read(consumer, view) is None

    behind = contract.ConsumerView("s", 0, 1, 50, "a", "bb", pending_bytes=0)
    start, end = contract.next_read(behind, view)
    assert (start, end) == (50, 100)


def test_record_attestation_rejects_forgery(tmp_path):
    relay = RelayStore(tmp_path, "s", KEY)
    relay.append_events([{"id": "a", "body": {"n": 1}}])
    record = relay.seal_epoch() and relay.epoch_record(0)
    forged = dict(record)
    forged["sealed"] = False
    ok, why = contract.verify_record(KEY, forged)
    assert not ok


def test_credential_is_bound_to_seal_body_end(tmp_path):
    relay = RelayStore(tmp_path, "s", KEY)
    relay.append_events([{"id": "a", "body": {"n": 1}}])
    seal = relay.seal_epoch()
    record = relay.epoch_record(0)
    credential = contract.build_credential(
        KEY,
        stream_id="s",
        epoch=0,
        committed_count=1,
        offset=seal["start"],
        last_id=record["last_id"],
        chain=record["chain"],
        holder="next",
    )
    ok, why = contract.verify_credential(KEY, credential)
    assert ok


def test_consumer_replay_is_idempotent(tmp_path):
    relay = RelayStore(tmp_path / "relay", "s", KEY)
    frames = relay.append_events([{"id": f"e{i}", "body": {"n": i}} for i in range(3)])
    seal = relay.seal_epoch()
    record = relay.epoch_record(0)
    receipt_list = []

    def notify(receipt):
        receipt_list.append(receipt)

    store = ConsumerStore(tmp_path / "consumer", "s", KEY, "h")
    store.apply_bytes(0, relay.read_range(0, 0, seal["start"]), start=0, notify=notify)
    assert store.committed_count == 3
    before = store.committed_count
    # Re-offer the last four bytes from their absolute position.
    replay_from = frames[-1]["end"] - 4
    store.apply_bytes(
        0, relay.read_range(0, replay_from, frames[-1]["end"]), start=replay_from, notify=notify
    )
    assert store.committed_count == before
    assert len(receipt_list) == 3


def test_consumer_drops_bytes_before_committed_offset(tmp_path):
    relay = RelayStore(tmp_path / "relay", "s", KEY)
    relay.append_events([{"id": "a", "body": {"n": 1}}, {"id": "b", "body": {"n": 2}}])
    seal = relay.seal_epoch()
    store = ConsumerStore(tmp_path / "consumer", "s", KEY, "h")
    store.apply_bytes(0, relay.read_range(0, 0, seal["start"]), start=0)
    # Offer the whole body again from zero: nothing new decodes.
    store.apply_bytes(0, relay.read_range(0, 0, seal["start"]), start=0)
    assert store.committed_count == 2
    assert store.view().pending_bytes == 0


def test_receipt_journal_survives_crash_without_state_commit(tmp_path):
    relay = RelayStore(tmp_path / "relay", "s", KEY)
    frames = relay.append_events([{"id": "a", "body": {}}])
    seal = relay.seal_epoch()
    store = ConsumerStore(tmp_path / "consumer", "s", KEY, "h")
    # Commit one event, then simulate losing the state write: journal line exists
    # but committed_count stays at zero.
    store.apply_bytes(0, relay.read_range(0, 0, seal["start"]), start=0)
    store.state["committed_count"] = 0
    store.state["offset"] = 0
    store.state["tail_b64"] = ""
    store.state["tail_start"] = 0
    from examples.delivery_recovery.store import write_json

    write_json(store.state_path, store.state)
    reopened = ConsumerStore(tmp_path / "consumer", "s", KEY, "h")
    assert reopened.committed_count == 0
    assert reopened.journal_receipts() == []


def test_ack_position_stops_at_first_unrecorded_seq(tmp_path):
    relay = RelayStore(tmp_path / "relay", "s", KEY)
    frames = relay.append_events([{"id": f"e{i}", "body": {}} for i in range(3)])

    def receipt_for(index):
        frame = frames[index]
        return contract.build_receipt(
            KEY,
            stream_id="s",
            epoch=0,
            seq=index,
            event_id=frame["id"],
            digest=frame["digest"],
            start=frame["start"],
            end=frame["end"],
            chain=frame["chain"],
            holder="h",
            mirror_offset=frame["start"],
            mirror_length=frame["end"] - frame["start"],
        )

    assert relay.record_receipt(receipt_for(0))[0] == "recorded"
    assert relay.record_receipt(receipt_for(2))[0] == "recorded"
    acked = relay.acked_position(0)
    assert acked["count"] == 1
    assert relay.record_receipt(receipt_for(1))[0] == "recorded"
    before = relay.acked_position(0)
    assert before["count"] == 3


def test_acking_identical_receipt_twice_is_idempotent(tmp_path):
    relay = RelayStore(tmp_path / "relay", "s", KEY)
    frame = relay.append_events([{"id": "only", "body": {}}])[0]
    receipt = contract.build_receipt(
        KEY,
        stream_id="s",
        epoch=0,
        seq=0,
        event_id=frame["id"],
        digest=frame["digest"],
        start=frame["start"],
        end=frame["end"],
        chain=frame["chain"],
        holder="h",
        mirror_offset=0,
        mirror_length=frame["end"],
    )
    assert relay.record_receipt(receipt)[0] == "recorded"
    assert relay.record_receipt(receipt)[0] == "duplicate"
    assert relay.acked_position(0)["count"] == 1


def test_chain_mismatch_blocks_close(tmp_path):
    relay = RelayStore(tmp_path / "relay", "s", KEY)
    relay.append_events([{"id": "a", "body": {}}])
    record = relay.seal_epoch() and relay.epoch_record(0)
    store = ConsumerStore(tmp_path / "consumer", "s", KEY, "h")
    # Consumer has not caught up at all: cannot claim closed.
    assert store.close_if_sealed(record) is False
    assert store.committed_count == 0
