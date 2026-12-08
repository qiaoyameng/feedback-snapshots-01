"""Signed key index for constant-memory random reverse lookup.

The full occurrence log can be much larger than RAM.  The key index stores
one row per key, and that row contains every occurrence location plus the
adopted occurrence and the exact amount::

    uint64 header_length | MessagePack header | bucket table | bucket data

Each fixed width table entry is
``<data offset uint64><byte length uint32><record count uint32><hmac 32>``,
and the HMAC covers exactly the bucket bytes.  A reverse lookup reads one
table entry and one bucket; it never scans the index, the occurrence log or
the manifest.
"""

import hashlib
import hmac
import os
import shutil
import struct
import tempfile

import msgpack

from .errors import LedgerError, ManifestError
from .money import canonical_yuan_text
from .signed import sign_file, verify_signed_file

FRAME_VERSION = 1
BUCKET_COUNT = 4096
PARTITION_COUNT = 64
_BUCKET_ENTRY = struct.Struct("<QII32s")
_BUCKET_DOMAIN = b"mgl1-key-bucket-v1"


def _bucket_for(key):
    return int.from_bytes(
        hashlib.sha256(key.encode("utf-8")).digest()[:4], "big"
    ) % BUCKET_COUNT


def spill_partitions(partition_dir, occurrence_rows, shard_files, sources):
    """Write occurrence rows into fixed partition spill files.

    Returns ``(partition_paths, packer, streams)``; the caller closes the
    streams.  Only one partition's worth of rows needs to stay resident when
    the rows themselves are streamed.
    """
    source_names = {info["shard"] for info in sources}
    partition_paths = [
        os.path.join(partition_dir, f"part-{index:02d}.mpk")
        for index in range(PARTITION_COUNT)
    ]
    packer = msgpack.Packer(use_bin_type=True)
    streams = [open(part, "wb") for part in partition_paths]
    try:
        for row in occurrence_rows:
            if row["source_shard"] not in source_names:
                raise ManifestError(
                    f"key index row references unknown source: {row['ord']}"
                )
            compact = {
                "ord": row["ord"],
                "key": row["key"],
                "kind": row["kind"],
                "vol": row["new_shard"],
                "rec": row["new_record"],
                "vol_file": shard_files[row["new_shard"]],
                "src": row["source_shard"],
                "off": row["offset"],
                "len": row["length"],
                "d": row["raw_digest"],
            }
            streams[_bucket_for(row["key"]) // PARTITION_COUNT].write(
                packer.pack(compact)
            )
    finally:
        for stream in streams:
            stream.close()
    return partition_paths, packer


def merge_key_index(path, partition_dir, partition_paths, adopted, amounts, signer):
    """Merge spill files into the signed, bucketed key index file."""
    packer = msgpack.Packer(use_bin_type=True)
    header = {
        "v": FRAME_VERSION,
        "buckets": BUCKET_COUNT,
        "bucket_entry_size": _BUCKET_ENTRY.size,
    }
    header_bytes = msgpack.packb(header, use_bin_type=True)
    table_offset = 8 + len(header_bytes)
    data_offset = table_offset + BUCKET_COUNT * _BUCKET_ENTRY.size
    table_entries = [None] * BUCKET_COUNT
    data_tmp = f"{path}.data.tmp"
    cursor = data_offset

    def build_bucket(bucket, grouped, data_stream):
        nonlocal cursor
        packed_bucket = b""
        count = 0
        for key, occurrences in grouped.items():
            occurrences.sort(key=lambda item: item["ord"])
            adopted_row = next(
                item for item in occurrences if item["ord"] == adopted[key]
            )
            amount = amounts[key]
            index_row = {
                "k": key,
                "slot": amount["slot"],
                "cents": amount["cents"],
                "yuan": canonical_yuan_text(amount["cents"]),
                "adopted": {
                    "ord": adopted_row["ord"],
                    "vol": adopted_row["vol"],
                    "rec": adopted_row["rec"],
                    "vol_file": adopted_row["vol_file"],
                    "src": adopted_row["src"],
                    "off": adopted_row["off"],
                    "len": adopted_row["len"],
                    "d": adopted_row["d"],
                },
                "occurrences": [
                    {
                        "ord": item["ord"],
                        "kind": item["kind"],
                        "vol": item["vol"],
                        "rec": item["rec"],
                        "vol_file": item["vol_file"],
                        "src": item["src"],
                        "off": item["off"],
                        "len": item["len"],
                        "d": item["d"],
                    }
                    for item in occurrences
                ],
            }
            packed_bucket += packer.pack(index_row)
            count += 1
        mac = hmac.new(
            signer.key, _BUCKET_DOMAIN + packed_bucket, hashlib.sha256
        ).digest()
        table_entries[bucket] = _BUCKET_ENTRY.pack(
            cursor, len(packed_bucket), count, mac
        )
        data_stream.write(packed_bucket)
        cursor += len(packed_bucket)

    buckets_per_partition = BUCKET_COUNT // PARTITION_COUNT
    with open(data_tmp, "wb") as data_stream:
        for partition_index, partition in enumerate(partition_paths):
            if not os.path.exists(partition):
                first_bucket = partition_index * buckets_per_partition
                for bucket in range(first_bucket, first_bucket + buckets_per_partition):
                    build_bucket(bucket, {}, data_stream)
                continue
            grouped_buckets = [dict() for _ in range(buckets_per_partition)]
            with open(partition, "rb") as stream:
                unpacker = msgpack.Unpacker(stream, read_size=64 * 1024, raw=False)
                for compact in unpacker:
                    bucket = _bucket_for(compact["key"])
                    local = bucket - partition_index * buckets_per_partition
                    grouped_buckets[local].setdefault(compact["key"], []).append(compact)
            os.remove(partition)
            for local, grouped in enumerate(grouped_buckets):
                build_bucket(
                    partition_index * buckets_per_partition + local,
                    grouped,
                    data_stream,
                )
    os.rmdir(partition_dir)

    tmp = f"{path}.tmp"
    with open(tmp, "wb") as stream:
        stream.write(struct.pack("<Q", len(header_bytes)))
        stream.write(header_bytes)
        for entry in table_entries:
            stream.write(entry)
        with open(data_tmp, "rb") as data_stream:
            shutil.copyfileobj(data_stream, stream, length=1024 * 1024)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)
    os.remove(data_tmp)
    digest = sign_file(path, signer)
    return {
        "file": os.path.basename(path),
        "digest": digest,
        "buckets": BUCKET_COUNT,
        "bucket_entry_size": _BUCKET_ENTRY.size,
    }


def build_key_index_streaming(
    path, occurrence_rows, adopted, amounts, shard_files, sources, signer
):
    """Build the key index from a streaming iterable of occurrence rows."""
    partition_dir = tempfile.mkdtemp(prefix="key-index-")
    partition_paths, _ = spill_partitions(
        partition_dir, occurrence_rows, shard_files, sources
    )
    return merge_key_index(
        path, partition_dir, partition_paths, adopted, amounts, signer
    )


class KeyIndex:
    """Random access to signed key index rows with one bucket in memory."""

    def __init__(self, path, keychain, key_id, budget=None, label="keyindex"):
        self.path = path
        self.keychain = keychain
        self.key_id = key_id
        self.budget = budget
        self.label = label
        self._stream = None
        self._table_offset = None
        self._entry_size = _BUCKET_ENTRY.size
        self._key = None

    def open(self):
        self._key = self.keychain.key(self.key_id)
        self._stream = open(self.path, "rb")
        header_length = struct.unpack("<Q", self._read(8))[0]
        header = msgpack.unpackb(self._read(header_length), raw=False)
        if header["bucket_entry_size"] != _BUCKET_ENTRY.size:
            raise ManifestError("unsupported key index bucket entry size")
        self._table_offset = 8 + header_length
        return self

    def verify_whole(self):
        """Stream the whole file once and check its signature sidecar."""
        return verify_signed_file(self.path, self.keychain)

    def close(self):
        if self._stream is not None:
            self._stream.close()
            self._stream = None

    def __enter__(self):
        return self.open()

    def __exit__(self, *exc):
        self.close()

    def _read(self, size):
        start = self._stream.tell()
        data = self._stream.read(size)
        if self.budget is not None:
            self.budget.record(self.label, start, len(data))
        if len(data) != size:
            raise LedgerError("key index is truncated")
        return data

    def lookup(self, key):
        bucket = _bucket_for(key)
        self._stream.seek(self._table_offset + bucket * self._entry_size)
        offset, packed_length, count, mac = _BUCKET_ENTRY.unpack(
            self._read(self._entry_size)
        )
        self._stream.seek(offset)
        packed = self._read(packed_length)
        expected_mac = hmac.new(
            self._key, _BUCKET_DOMAIN + packed, hashlib.sha256
        ).digest()
        if not hmac.compare_digest(mac, expected_mac):
            raise LedgerError("key index bucket MAC verification failed")
        unpacker = msgpack.Unpacker(raw=False)
        unpacker.feed(packed)
        for _ in range(count):
            row = unpacker.unpack()
            if row["k"] == key:
                return row
        raise KeyError(key)
