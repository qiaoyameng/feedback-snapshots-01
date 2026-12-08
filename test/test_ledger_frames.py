"""Signed shard frame regressions: identity, boundaries, targeted reads."""

import os

import pytest

from msgpack.ledger import FrameError, Keychain, ShardReader, Signer, SignatureError
from msgpack.ledger.frames import ShardWriter, write_shard


def _records():
    first = b"\x82\xa1k\xa3foo\xa1a\xcd\x30\x39"
    second = b"\x82\xa1k\xa3bar\xa1a\x05"
    yield first, 0, len(first), 0, "phys-0"
    yield second, 100, 100 + len(second), 1, "phys-0"


def test_writer_streaming_and_frame_roundtrip(tmp_path):
    signer = Signer("k1", b"key")
    base = os.path.join(tmp_path, "0000-vol0000")
    writer = ShardWriter(base, "vol0000", 0, b"\x00" * 32, signer)
    for record in _records():
        writer.add_record(*record)
    digest = writer.close()

    for suffix in (".frame", ".idx", ".sig"):
        assert os.path.exists(base + suffix)

    reader = ShardReader(base, Keychain([("k1", b"key")])).open()
    try:
        assert reader.shard_id == "vol0000"
        assert reader.index == 0
        assert reader.content_digest == digest
        assert reader.record_count() == 2
        reader.verify_index_table()
        reader.deep_verify()
        original, start, end, ordinal, source, _ = reader.read_record(1)
        assert ordinal == 1 and source == "phys-0"
        assert start == 100 and end == 100 + len(original)
    finally:
        reader.close()


def test_write_shard_helper_matches_writer(tmp_path):
    signer = Signer("k1", b"key")
    base = os.path.join(tmp_path, "s")
    digest = write_shard(base, "vol", 0, b"\x00" * 32, _records(), signer)
    reader = ShardReader(base, Keychain([("k1", b"key")])).open()
    try:
        assert reader.content_digest == digest
        assert reader.read_record(0)[3] == 0
    finally:
        reader.close()


def test_footer_signature_rejects_unknown_and_wrong_key(tmp_path):
    signer = Signer("k1", b"key")
    base = os.path.join(tmp_path, "s")
    write_shard(base, "vol", 0, b"\x00" * 32, _records(), signer)

    with pytest.raises(SignatureError):
        ShardReader(base, Keychain([("other", b"key")])).open()
    with pytest.raises(SignatureError):
        ShardReader(base, Keychain([("k1", b"wrong")])).open()


def test_missing_sidecars_and_bad_tail_are_detected(tmp_path):
    signer = Signer("k1", b"key")
    base = os.path.join(tmp_path, "s")
    write_shard(base, "vol", 0, b"\x00" * 32, _records(), signer)

    with open(base + ".frame", "r+b") as stream:
        stream.seek(-4, os.SEEK_END)
        stream.write(b"XXXX")
    with pytest.raises(FrameError):
        ShardReader(base, Keychain([("k1", b"key")])).open()

    with open(base + ".frame", "r+b") as stream:
        stream.seek(-4, os.SEEK_END)
        stream.write(b"MGL1")
    os.remove(base + ".sig")
    with pytest.raises(SignatureError):
        ShardReader(base, Keychain([("k1", b"key")])).open()

    os.remove(base + ".idx")
    with pytest.raises(FileNotFoundError):
        ShardReader(base, Keychain([("k1", b"key")])).open()


def test_tampered_envelope_and_index_row_are_detected(tmp_path):
    signer = Signer("k1", b"key")
    keychain = Keychain([("k1", b"key")])
    base = os.path.join(tmp_path, "s")
    write_shard(base, "vol", 0, b"\x00" * 32, _records(), signer)

    reader = ShardReader(base, keychain).open()
    envelope_pos, _, _ = reader._index_entry(0)
    reader.close()

    with open(base + ".frame", "r+b") as stream:
        stream.seek(envelope_pos + 2)
        byte = stream.read(1)
        stream.seek(envelope_pos + 2)
        stream.write(bytes([byte[0] ^ 0xFF]))
    reader = ShardReader(base, keychain).open()
    with pytest.raises(FrameError):
        reader.read_record(0)
    reader.close()

    with open(base + ".idx", "r+b") as stream:
        byte = stream.read(1)
        stream.seek(0)
        stream.write(bytes([byte[0] ^ 0xFF]))
    reader = ShardReader(base, keychain).open()
    with pytest.raises(SignatureError):
        reader.read_record(0)
    with pytest.raises(SignatureError):
        reader.verify_index_table()
    reader.close()


def test_hash_chains_have_independent_identities(tmp_path):
    signer = Signer("k1", b"key")
    keychain = Keychain([("k1", b"key")])
    first = os.path.join(tmp_path, "a")
    second = os.path.join(tmp_path, "b")
    parent = b"\x00" * 32
    digest_a = write_shard(first, "vol0", 0, parent, _records(), signer)
    digest_b = write_shard(second, "vol1", 1, digest_a, _records(), signer)

    reader_a = ShardReader(first, keychain).open()
    reader_b = ShardReader(second, keychain).open()
    try:
        assert reader_a.footer["parent"] == parent
        assert reader_b.footer["parent"] == digest_a
        assert reader_b.content_digest == digest_b
        assert digest_a != digest_b
    finally:
        reader_a.close()
        reader_b.close()
