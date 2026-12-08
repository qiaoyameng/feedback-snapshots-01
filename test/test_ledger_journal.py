"""Signed event journal regressions: replay, anchors and crash repair."""

import os

import pytest

from msgpack.ledger import Journal, JournalError, Signer

SIGNER = Signer("k1", b"journal-secret")
OTHER = Signer("k1", b"other-secret")


def test_replay_reconstructs_events_and_acks(tmp_path):
    path = os.path.join(tmp_path, "journal")
    journal = Journal(path, SIGNER)
    event, already = journal.deliver("evt-1", {"type": "delivery", "amount": 100})
    assert already is False
    journal.acknowledge("evt-1", "consumer-1")

    reopened = Journal(path, SIGNER)
    events = reopened.replay()
    assert [event["event_id"] for event in events] == ["evt-1", "ack:evt-1:consumer-1:1"]
    assert reopened.ack_history("evt-1")[0]["consumer"] == "consumer-1"
    assert reopened.deliver("evt-1", {"type": "delivery"})[1] is True
    assert len(reopened.events()) == 2


def test_duplicate_event_id_is_rejected_on_append(tmp_path):
    journal = Journal(os.path.join(tmp_path, "journal"), SIGNER)
    journal.deliver("evt-1", {"type": "delivery"})
    with pytest.raises(JournalError):
        journal.append({"event_id": "evt-1", "type": "other"})


def test_wrong_key_and_tampered_tail_are_rejected(tmp_path):
    path = os.path.join(tmp_path, "journal")
    journal = Journal(path, SIGNER)
    journal.deliver("evt-1", {"type": "delivery"})

    with pytest.raises(JournalError):
        Journal(path, OTHER).replay()

    with open(journal.tail_path, "r+b") as stream:
        stream.seek(2)
        byte = stream.read(1)
        stream.seek(2)
        stream.write(bytes([byte[0] ^ 0xFF]))
    with pytest.raises(JournalError):
        Journal(path, SIGNER).replay()


def test_truncated_record_is_repairable_and_history_is_preserved(tmp_path):
    path = os.path.join(tmp_path, "journal")
    journal = Journal(path, SIGNER)
    journal.deliver("evt-1", {"type": "delivery"})
    journal.deliver("evt-2", {"type": "delivery"})
    journal.acknowledge("evt-1", "consumer-1")
    good_size = os.path.getsize(path)

    journal.deliver("evt-3", {"type": "delivery"})
    with open(path, "r+b") as stream:
        stream.truncate(good_size + 3)
    with pytest.raises(JournalError):
        Journal(path, SIGNER).replay()

    repaired = Journal(path, SIGNER)
    events = repaired.replay(repair=True)
    assert [event["event_id"] for event in events] == [
        "evt-1",
        "evt-2",
        "ack:evt-1:consumer-1:2",
    ]
    assert os.path.getsize(path) == good_size
    assert Journal(path, SIGNER).replay() == events


def test_hash_chain_tampering_is_detected(tmp_path):
    path = os.path.join(tmp_path, "journal")
    journal = Journal(path, SIGNER)
    journal.deliver("evt-1", {"type": "delivery"})
    journal.deliver("evt-2", {"type": "delivery"})

    with open(path, "r+b") as stream:
        stream.seek(1)
        byte = stream.read(1)
        stream.seek(1)
        stream.write(bytes([byte[0] ^ 0x01]))
    with pytest.raises(JournalError):
        Journal(path, SIGNER).replay()


def test_acknowledging_unknown_event_fails(tmp_path):
    journal = Journal(os.path.join(tmp_path, "journal"), SIGNER)
    with pytest.raises(JournalError):
        journal.acknowledge("missing", "consumer-1")
