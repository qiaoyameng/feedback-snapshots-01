"""Signed key index regressions: bucketed random access and MACs."""

import os

import pytest

from msgpack.ledger import Keychain, Signer
from msgpack.ledger.errors import LedgerError
from msgpack.ledger.key_index import (
    BUCKET_COUNT,
    KeyIndex,
    _bucket_for,
    build_key_index_streaming,
)

SIGNER = Signer("k1", b"key-index-secret")
KEYCHAIN = Keychain([("k1", b"key-index-secret")])


def _rows_and_maps():
    rows = []
    adopted = {}
    amounts = {}
    shard_files = {"vol0000": "shards/0000-vol0000"}
    for ordinal in range(6):
        key = f"acct-{ordinal % 3:04d}"
        rows.append(
            {
                "ord": ordinal,
                "key": key,
                "kind": "cents",
                "cents": (ordinal + 1) * 100,
                "source_shard": "phys-a",
                "source_index": 0,
                "offset": ordinal * 50,
                "length": 40,
                "raw_digest": bytes([ordinal]) * 32,
                "new_shard": "vol0000",
                "new_record": ordinal,
            }
        )
        adopted[key] = ordinal
    for slot, key in enumerate(sorted(adopted)):
        amounts[key] = {"slot": slot, "cents": (adopted[key] + 1) * 100}
    return rows, adopted, amounts, shard_files


def test_streaming_builder_lookup_and_all_occurrences(tmp_path):
    rows, adopted, amounts, shard_files = _rows_and_maps()
    sources = [{"shard": "phys-a"}]
    path = os.path.join(tmp_path, "key-index.bin")
    info = build_key_index_streaming(
        path, iter(rows), adopted, amounts, shard_files, sources, SIGNER
    )
    assert os.path.exists(f"{path}.sig")
    assert info["buckets"] == BUCKET_COUNT

    index = KeyIndex(path, KEYCHAIN, "k1").open()
    try:
        row = index.lookup("acct-0001")
        assert row["cents"] == amounts["acct-0001"]["cents"]
        assert row["adopted"]["ord"] == adopted["acct-0001"]
        assert [item["ord"] for item in row["occurrences"]] == [1, 4]
        assert row["adopted"]["vol_file"] == "shards/0000-vol0000"
        with pytest.raises(KeyError):
            index.lookup("missing")
    finally:
        index.close()


def test_bucket_mac_rejects_tampered_bucket(tmp_path):
    rows, adopted, amounts, shard_files = _rows_and_maps()
    path = os.path.join(tmp_path, "key-index.bin")
    build_key_index_streaming(
        path, rows, adopted, amounts, shard_files, [{"shard": "phys-a"}], SIGNER
    )
    index = KeyIndex(path, KEYCHAIN, "k1").open()
    key = "acct-0001"
    bucket = _bucket_for(key)
    table_position = index._table_offset + bucket * index._entry_size
    index.close()

    with open(path, "r+b") as stream:
        stream.seek(table_position + index._entry_size - 1)
        byte = stream.read(1)
        stream.seek(table_position + index._entry_size - 1)
        stream.write(bytes([byte[0] ^ 0x01]))

    index = KeyIndex(path, KEYCHAIN, "k1").open()
    with pytest.raises(LedgerError):
        index.lookup(key)
    index.close()


def test_unknown_signing_key_is_rejected(tmp_path):
    rows, adopted, amounts, shard_files = _rows_and_maps()
    path = os.path.join(tmp_path, "key-index.bin")
    build_key_index_streaming(
        path, rows, adopted, amounts, shard_files, [{"shard": "phys-a"}], SIGNER
    )
    with pytest.raises(LedgerError):
        KeyIndex(path, Keychain([("k1", b"k")]), "other").open()
    wrong = KeyIndex(path, Keychain([("k1", b"wrong-secret")]), "k1").open()
    with pytest.raises(LedgerError):
        wrong.lookup("acct-0000")
    wrong.close()
