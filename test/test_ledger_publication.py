"""End-to-end fault regressions for signed ledger publications."""

import os

import msgpack
import pytest

from msgpack.ledger import (
    IOBudget,
    Journal,
    Keychain,
    ManifestError,
    Publication,
    PublicationError,
    Publisher,
    SignatureError,
    Signer,
    write_signed,
)
from msgpack.ledger.legacy import ArchiveView, write_legacy_shard

SIGNER = Signer("k1", b"unit-test-secret")
KEYCHAIN = Keychain([("k1", b"unit-test-secret")])


def _build_inputs(tmp_path):
    first = os.path.join(tmp_path, "phys-a.mpk")
    second = os.path.join(tmp_path, "phys-b.mpk")
    write_legacy_shard(
        first,
        [
            {"k": "acct-dup", "a": 111},
            {"k": "acct-text", "a": "12.34"},
            {"k": "acct-dup", "a": 222},
            {"k": "acct-early", "a": 100},
        ],
    )
    write_legacy_shard(
        second,
        [
            {"k": "acct-dup", "a": 333},
            {"k": "acct-identical", "a": 777},
            {"k": "acct-identical", "a": 777},
            {"k": "acct-early", "a": 200},
            {"k": "acct-only-b", "a": "0.05"},
        ],
    )
    return [(first, "phys-a"), (second, "phys-b")]


@pytest.fixture()
def published(tmp_path):
    inputs = _build_inputs(tmp_path)
    root = os.path.join(tmp_path, "pub")
    journal_path = os.path.join(tmp_path, "journal.mpk")
    journal = Journal(journal_path, SIGNER)
    publisher = Publisher(root, inputs, SIGNER, shard_target_bytes=1)
    event, already = publisher.publish(journal)
    assert already is False
    publication = Publication.open(root, KEYCHAIN)
    publication.verify(deep=True)
    return {
        "root": root,
        "inputs": inputs,
        "journal_path": journal_path,
        "event": event,
        "publication": publication,
    }


def test_last_wins_rule_and_exact_amounts(published):
    publication = published["publication"]
    manifest = publication.manifest
    assert manifest["rule"] == "last-wins"
    assert manifest["total_cents"] == 333 + 1234 + 200 + 777 + 5
    assert manifest["total_yuan"] == "25.49"

    result = publication.lookup("acct-dup")
    assert result.cents == 333
    assert result.yuan_text == "3.33"
    assert [item["ord"] for item in result.occurrences] == [0, 2, 4]
    assert result.adopted["ord"] == 4
    assert result.adopted["src"] == "phys-b"

    text_result = publication.lookup("acct-text")
    assert text_result.cents == 1234 and text_result.yuan_text == "12.34"
    assert text_result.occurrences[0]["kind"] == "yuan_text"


def test_duplicate_key_spans_repartitioned_shards(published):
    publication = published["publication"]
    assert len(publication.manifest["shards"]) >= 2
    result = publication.lookup("acct-dup")
    volumes = {item["vol"] for item in result.occurrences}
    assert len(volumes) >= 2
    assert result.adopted["src"] == "phys-b"
    assert result.cents == 333


def test_early_corruption_keeps_last_value_but_is_caught(published):
    publication = published["publication"]
    result = publication.lookup("acct-early")
    early, last = result.occurrences

    legacy_path = publication.paths.legacy_file(early["src"])
    with open(legacy_path, "r+b") as stream:
        stream.seek(early["off"] + early["len"] - 1)
        byte = stream.read(1)
        stream.seek(early["off"] + early["len"] - 1)
        stream.write(bytes([byte[0] ^ 0x01]))

    archived = [
        (publication.paths.legacy_file(name), name) for _, name in published["inputs"]
    ]
    view = ArchiveView.parse(archived)
    assert view.adopted["acct-early"].cents == 200
    tampered = next(
        occurrence
        for occurrence in view.occurrences
        if occurrence.key == "acct-early" and occurrence.ordinal == early["ord"]
    )
    assert tampered.cents != 100

    with pytest.raises(ManifestError):
        Publication.open(published["root"], KEYCHAIN).verify()

    pristine = ArchiveView.parse(published["inputs"])
    assert pristine.adopted["acct-early"].cents == 200
    assert pristine.adopted["acct-early"].ordinal == last["ord"]


def test_identical_credential_swap_is_detected_by_provenance(published):
    publication = published["publication"]
    rows = publication.lookup("acct-identical").occurrences
    assert len(rows) == 2

    targets = []
    payloads = []
    for row in rows:
        base = os.path.join(published["root"], row["vol_file"])
        reader = publication._open_shard(base, f"shard:{row['vol']}")
        try:
            offset, length, _ = reader._index_entry(row["rec"])
            original, _, _, ordinal, source, _ = reader.read_record(row["rec"])
        finally:
            reader.close()
        assert ordinal == row["ord"] and source == row["src"]
        payloads.append(original)
        targets.append((base + ".frame", offset, length))
    assert payloads[0] == payloads[1]
    assert targets[0][0] != targets[1][0]

    bodies = []
    for path, offset, length in targets:
        with open(path, "rb") as stream:
            stream.seek(offset)
            bodies.append(stream.read(length))
    for (path, offset, _), body in zip(targets, reversed(bodies)):
        with open(path, "r+b") as stream:
            stream.seek(offset)
            stream.write(body)

    with pytest.raises((ManifestError, SignatureError)):
        Publication.open(published["root"], KEYCHAIN).verify()


def test_unfounded_source_shard_and_source_tampering_are_caught(published):
    publication = published["publication"]
    victim = publication.manifest["sources"][1]["shard"]
    legacy_path = publication.paths.legacy_file(victim)

    with open(legacy_path, "r+b") as stream:
        stream.seek(7)
        byte = stream.read(1)
        stream.seek(7)
        stream.write(bytes([byte[0] ^ 0xFF]))
    with pytest.raises(ManifestError):
        Publication.open(published["root"], KEYCHAIN).verify()

    os.remove(legacy_path)
    with pytest.raises(ManifestError):
        Publication.open(published["root"], KEYCHAIN).verify()


def test_occurrence_log_offset_claim_is_bound_to_physical_archive(published):
    publication = published["publication"]
    log_path = publication.paths.occurrence_log
    rows = list(publication._stream_occurrences())
    rows[0]["offset"] += 1
    packer = msgpack.Packer(use_bin_type=True)
    with open(log_path, "wb") as stream:
        for row in rows:
            stream.write(packer.pack(row))
    write_signed(log_path, open(log_path, "rb").read(), SIGNER)
    with pytest.raises(ManifestError):
        Publication.open(published["root"], KEYCHAIN).verify()


def test_interrupted_building_status_and_unsigned_artifacts_are_rejected(tmp_path):
    inputs = _build_inputs(tmp_path)
    root = os.path.join(tmp_path, "pub2")
    journal = Journal(os.path.join(tmp_path, "j2.mpk"), SIGNER)
    publisher = Publisher(root, inputs, SIGNER)
    publisher.publish(journal)
    paths = Publication.open(root, KEYCHAIN).paths

    building = {
        "v": 1,
        "publication_id": Publication.open(root, KEYCHAIN).manifest["publication_id"],
        "state": "building",
    }
    write_signed(paths.status, msgpack.packb(building, use_bin_type=True), SIGNER)
    with pytest.raises(PublicationError):
        Publication.open(root, KEYCHAIN)

    publisher.publish(journal)
    os.remove(f"{paths.canonical_base}.sig")
    with pytest.raises((PublicationError, SignatureError)):
        Publication.open(root, KEYCHAIN)

    publisher.publish(journal)
    shard_base = os.path.join(root, Publication.open(root, KEYCHAIN).manifest["shards"][0]["file_base"])
    os.remove(f"{shard_base}.sig")
    with pytest.raises(SignatureError):
        Publication.open(root, KEYCHAIN).verify()


def test_retry_delivers_one_event_and_ack_history_is_replayable(published):
    journal = Journal(published["journal_path"], SIGNER)
    sealed = [event for event in journal.events() if event["type"] == "publication.sealed"]
    assert len(sealed) == 1

    publisher = Publisher(published["root"], published["inputs"], SIGNER, shard_target_bytes=1)
    _, already = publisher.publish(journal)
    assert already is True
    assert len(journal.events()) == 1

    journal.acknowledge(sealed[0]["event_id"], "consumer-a")
    journal.acknowledge(sealed[0]["event_id"], "consumer-b")
    replayed = Journal(published["journal_path"], SIGNER)
    replayed.replay()
    history = replayed.ack_history(sealed[0]["event_id"])
    assert [ack["consumer"] for ack in history] == ["consumer-a", "consumer-b"]
    assert len([event for event in replayed.events() if event["type"] == "publication.sealed"]) == 1


def test_repartition_changes_offsets_but_keeps_identity_and_amounts(tmp_path):
    inputs = _build_inputs(tmp_path)
    root_a = os.path.join(tmp_path, "a")
    root_b = os.path.join(tmp_path, "b")
    journal_a = Journal(os.path.join(tmp_path, "ja.mpk"), SIGNER)
    journal_b = Journal(os.path.join(tmp_path, "jb.mpk"), SIGNER)
    Publisher(root_a, inputs, SIGNER, shard_target_bytes=64).publish(journal_a)
    Publisher(root_b, inputs, SIGNER, shard_target_bytes=4096).publish(journal_b)

    pub_a = Publication.open(root_a, KEYCHAIN)
    pub_b = Publication.open(root_b, KEYCHAIN)
    assert pub_a.manifest["publication_id"] == pub_b.manifest["publication_id"]
    layouts_a = [
        (item["vol"], item["rec"])
        for item in pub_a.lookup("acct-dup").occurrences
    ]
    layouts_b = [
        (item["vol"], item["rec"])
        for item in pub_b.lookup("acct-dup").occurrences
    ]
    assert layouts_a != layouts_b
    for key in ("acct-dup", "acct-text", "acct-early"):
        assert pub_a.lookup(key).cents == pub_b.lookup(key).cents
    pub_b.verify(deep=True)

    adopted = pub_a.lookup("acct-dup").adopted
    base = os.path.join(root_a, adopted["vol_file"])
    reader = pub_a._open_shard(base, f"shard:{adopted['vol']}")
    try:
        new_offset, _, _ = reader._index_entry(adopted["rec"])
    finally:
        reader.close()
    assert new_offset != adopted["off"]
    assert adopted["off"] < os.path.getsize(
        os.path.join(root_a, "legacy", adopted["src"])
    )


def test_lookup_is_reopenable_with_fresh_budget(published):
    publication = Publication.open(published["root"], KEYCHAIN, IOBudget())
    result = publication.lookup("acct-only-b")
    assert result.cents == 5
    assert publication.budget.bytes_read > 0
    reopened = Publication.open(published["root"], KEYCHAIN, IOBudget())
    assert reopened.budget.bytes_read == 0
    reopened.lookup("acct-only-b")
    assert reopened.budget.bytes_read == publication.budget.bytes_read


def test_key_index_tampering_is_detected_without_manifest_scan(published):
    from msgpack.ledger.key_index import KeyIndex, _bucket_for

    publication = published["publication"]
    index_path = publication.paths.key_index
    index = KeyIndex(index_path, KEYCHAIN, "k1")
    index.open()
    bucket = _bucket_for("acct-only-b")
    mac_position = (
        index._table_offset
        + bucket * index._entry_size
        + index._entry_size
        - 1
    )
    index.close()

    with open(index_path, "r+b") as stream:
        stream.seek(mac_position)
        byte = stream.read(1)
        stream.seek(mac_position)
        stream.write(bytes([byte[0] ^ 0x01]))
    with pytest.raises(Exception):
        Publication.open(published["root"], KEYCHAIN).lookup("acct-only-b")


def test_unknown_key_raises_keyerror(published):
    with pytest.raises(KeyError):
        published["publication"].lookup("does-not-exist")
