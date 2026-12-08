"""Legacy MessagePack monthly archive reading and the last-wins view.

A legacy shard is a sequence of MessagePack objects, each a map with a
string key ``k`` and an amount ``a`` encoded either as integer cents or as
canonical decimal yuan text.  The same key may occur many times, even across
different physical shards; the legacy view adopts only the last occurrence.
Every occurrence is still recorded because the signed publication has to
authenticate the early ones too.
"""

import hashlib
import os
from dataclasses import dataclass

import msgpack

from .money import CENTS, YUAN_TEXT, canonical_yuan_text, decode_amount


@dataclass(frozen=True)
class Occurrence:
    """One physical appearance of a key in the legacy archive."""

    ordinal: int
    source_shard: str
    source_index: int
    offset: int
    length: int
    key: str
    kind: str
    cents: int
    raw_digest: bytes
    raw: bytes = b""

    def to_map(self):
        return {
            "ord": self.ordinal,
            "source_shard": self.source_shard,
            "source_index": self.source_index,
            "offset": self.offset,
            "length": self.length,
            "key": self.key,
            "kind": self.kind,
            "cents": self.cents,
            "raw_digest": self.raw_digest,
        }

    @classmethod
    def from_map(cls, data):
        return cls(
            ordinal=data["ord"],
            source_shard=data["source_shard"],
            source_index=data["source_index"],
            offset=data["offset"],
            length=data["length"],
            key=data["key"],
            kind=data["kind"],
            cents=data["cents"],
            raw_digest=data["raw_digest"],
        )


def write_legacy_shard(path, records):
    """Write a legacy shard from ``{"k": ..., "a": ...}`` record dicts."""
    packer = msgpack.Packer(use_bin_type=True)
    with open(path, "wb") as stream:
        for record in records:
            stream.write(packer.pack({"k": record["k"], "a": record["a"]}))
        stream.flush()
        os.fsync(stream.fileno())


def iter_legacy_shard(path, shard_id, index, start_ordinal=0, include_raw=True):
    """Yield :class:`Occurrence` objects by streaming one legacy shard.

    Only the msgpack unpacker's small read buffer is held in memory, so
    shards much larger than available RAM can be parsed.  A separate file
    handle extracts raw record bytes so seeking never disturbs the
    unpacker's buffered position.  Set ``include_raw=False`` when only
    metadata is needed so the yielded objects never retain record bytes.
    """
    with open(path, "rb") as stream, open(path, "rb") as raw_stream:
        unpacker = msgpack.Unpacker(stream, read_size=64 * 1024, raw=False)
        ordinal = start_ordinal
        while True:
            offset = unpacker.tell()
            try:
                record = unpacker.unpack()
            except msgpack.OutOfData:
                return
            end = unpacker.tell()
            if not isinstance(record, dict) or "k" not in record or "a" not in record:
                raise ValueError(f"legacy record at {shard_id}:{offset} is not a ledger entry")
            key = record["k"]
            if not isinstance(key, str):
                raise ValueError(f"legacy record at {shard_id}:{offset} has a non-string key")
            kind, cents = decode_amount(record["a"])
            raw_stream.seek(offset)
            raw = raw_stream.read(end - offset)
            yield Occurrence(
                ordinal=ordinal,
                source_shard=shard_id,
                source_index=index,
                offset=offset,
                length=end - offset,
                key=key,
                kind=kind,
                cents=cents,
                raw_digest=hashlib.sha256(raw).digest(),
                raw=raw if include_raw else b"",
            )
            ordinal += 1


def file_digest(path):
    hasher = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.digest()


class ArchiveView:
    """Materialized last-wins view plus every recorded occurrence."""

    def __init__(self, occurrences, shard_infos):
        self.occurrences = occurrences
        self.shard_infos = shard_infos
        by_key = {}
        for occurrence in occurrences:
            by_key.setdefault(occurrence.key, []).append(occurrence)
        self._by_key = by_key
        self.adopted = {key: group[-1] for key, group in by_key.items()}
        self.total_cents = sum(item.cents for item in self.adopted.values())

    @classmethod
    def parse(cls, shards):
        """Parse ``[(path, shard_id), ...]`` in physical order."""
        occurrences = []
        shard_infos = []
        ordinal = 0
        for index, (path, shard_id) in enumerate(shards):
            size = os.path.getsize(path)
            digest = file_digest(path)
            shard_infos.append(
                {
                    "shard": shard_id,
                    "index": index,
                    "path": path,
                    "size": size,
                    "digest": digest,
                }
            )
            for occurrence in iter_legacy_shard(
                path, shard_id, index, ordinal, include_raw=False
            ):
                occurrences.append(occurrence)
                ordinal = occurrence.ordinal + 1
        return cls(occurrences, shard_infos)

    def keys(self):
        return sorted(self._by_key)

    def occurrences_of(self, key):
        return list(self._by_key[key])

    def adopted_value(self, key):
        return self.adopted[key]

    def yuan_text(self, key):
        return canonical_yuan_text(self.adopted[key].cents)

    def total_yuan_text(self):
        return canonical_yuan_text(self.total_cents)

    def amount_kinds_seen(self):
        return {CENTS, YUAN_TEXT}
