"""Signed shard frames with independent per-shard identity and boundaries.

Files per shard:

``<path>.frame``
    ``magic | header (MessagePack) | record envelopes... | footer |
    footer length (uint64 LE) | tail magic``.
``<path>.idx``
    Fixed width 80 byte directory rows, one per record, appended while the
    envelopes are written.  Row ``i`` can be read directly at
    ``i * 80``; it names the envelope offset/length and carries an HMAC.
``<path>.sig``
    HMAC over the MessagePack encoded signed footer.

Every shard owns an independent identity: its index, the digest of the
previous shard (a hash chain), a content digest and an index table digest.
The signed footer and per-row MACs let a verifier authenticate any single
record with two targeted reads instead of scanning the shard.
"""

import hashlib
import hmac
import os
import struct

import msgpack

from .errors import FrameError, SignatureError

MAGIC = b"MGL1"
FRAME_VERSION = 1
CANONICAL_SHARD = "canonical"
_FOOTER_LEN_SIZE = 8
_INDEX_ENTRY = struct.Struct("<QQ32s32s")
_INDEX_DOMAIN = b"mgl1-index-entry-v1"


def _tail_start(file_size):
    if file_size < len(MAGIC) * 2 + _FOOTER_LEN_SIZE:
        raise FrameError("file is too small to contain a frame")
    return file_size - len(MAGIC) - _FOOTER_LEN_SIZE


class Signer:
    """HMAC signer for shard footers."""

    def __init__(self, key_id, key):
        self.key_id = key_id
        self.key = bytes(key)

    def sign_footer(self, footer_bytes):
        return hmac.new(self.key, footer_bytes, hashlib.sha256).digest()


class Keychain:
    """Trusted key_id -> key mapping used when verifying boundaries."""

    def __init__(self, keys):
        self._keys = dict(keys)

    def key(self, key_id):
        try:
            return self._keys[key_id]
        except KeyError as exc:
            raise SignatureError(f"unknown signing key: {key_id!r}") from exc


def _pack_envelope(original, start, end, ordinal, source_shard):
    return msgpack.packb(
        {"ord": ordinal, "src": source_shard, "s": start, "e": end, "b": original}
    )


class ShardWriter:
    """Streaming shard writer; records are never buffered in memory."""

    def __init__(self, path, shard_id, index, parent_digest, signer):
        self.path = path
        self.shard_id = shard_id
        self.index = index
        self.parent_digest = parent_digest
        self.signer = signer
        self._frame_tmp = f"{path}.frame.tmp"
        self._idx_tmp = f"{path}.idx.tmp"
        self._frame = open(self._frame_tmp, "wb")
        self._idx = open(self._idx_tmp, "wb")
        self._hasher = hashlib.sha256()
        self._index_hasher = hashlib.sha256()
        self.record_count = 0
        header = {
            "v": FRAME_VERSION,
            "shard": shard_id,
            "index": index,
            "parent": parent_digest,
        }
        header_bytes = msgpack.packb(header)
        self._frame.write(MAGIC)
        self._frame.write(header_bytes)
        self._hasher.update(MAGIC)
        self._hasher.update(header_bytes)
        self._sealed = False

    def add_record(self, original, start, end, ordinal, source_shard):
        envelope = _pack_envelope(original, start, end, ordinal, source_shard)
        envelope_hash = hashlib.sha256(envelope).digest()
        offset = self._frame.tell()
        entry_mac = hmac.new(
            self.signer.key,
            _INDEX_DOMAIN + struct.pack("<QQ", offset, len(envelope)) + envelope_hash,
            hashlib.sha256,
        ).digest()
        index_entry = _INDEX_ENTRY.pack(offset, len(envelope), envelope_hash, entry_mac)
        self._frame.write(envelope)
        self._idx.write(index_entry)
        self._hasher.update(envelope)
        self._index_hasher.update(index_entry)
        self.record_count += 1

    def close(self):
        """Seal the frame, persist both files and write the signature."""
        if self._sealed:
            return self.content_digest
        footer = {
            "v": FRAME_VERSION,
            "shard": self.shard_id,
            "index": self.index,
            "parent": self.parent_digest,
            "records": self.record_count,
            "index_entry_size": _INDEX_ENTRY.size,
            "index_digest": self._index_hasher.digest(),
            "digest": self._hasher.digest(),
        }
        footer_bytes = msgpack.packb(footer, use_bin_type=True)
        self._frame.write(footer_bytes)
        self._frame.write(struct.pack("<Q", len(footer_bytes)))
        self._frame.write(MAGIC)
        self._frame.flush()
        self._idx.flush()
        os.fsync(self._frame.fileno())
        os.fsync(self._idx.fileno())
        self._frame.close()
        self._idx.close()

        frame_path = f"{self.path}.frame"
        idx_path = f"{self.path}.idx"
        sig_path = f"{self.path}.sig"
        os.replace(self._frame_tmp, frame_path)
        os.replace(self._idx_tmp, idx_path)
        sig_record = msgpack.packb(
            {
                "v": FRAME_VERSION,
                "key_id": self.signer.key_id,
                "shard": self.shard_id,
                "index": self.index,
                "footer_digest": hashlib.sha256(footer_bytes).digest(),
                "sig": self.signer.sign_footer(footer_bytes),
            },
            use_bin_type=True,
        )
        sig_tmp = f"{sig_path}.tmp"
        with open(sig_tmp, "wb") as stream:
            stream.write(sig_record)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(sig_tmp, sig_path)
        self._sealed = True
        return self.content_digest

    @property
    def content_digest(self):
        return self._hasher.digest()


def write_shard(path, shard_id, index, parent_digest, records, signer):
    """Write and sign one shard from a streaming iterable of record tuples."""
    writer = ShardWriter(path, shard_id, index, parent_digest, signer)
    for original, start, end, ordinal, source_shard in records:
        writer.add_record(original, start, end, ordinal, source_shard)
    return writer.close()


def _read_exact(stream, size):
    data = stream.read(size)
    if len(data) != size:
        raise FrameError("truncated frame")
    return data


class ShardReader:
    """Random access to a signed shard without scanning its payload."""

    def __init__(self, path, keychain):
        self.path = path
        self.keychain = keychain
        self._footer = None
        self._footer_bytes = None
        self._signature = None
        self._stream = None
        self._idx_stream = None
        self._key = None

    def open(self, stream_factory=None):
        if stream_factory is None:
            stream_factory = lambda path: open(path, "rb")
        self._stream = stream_factory(f"{self.path}.frame")
        self._idx_stream = stream_factory(f"{self.path}.idx")
        self._load_footer()
        self._verify_signature()
        return self

    def close(self):
        for stream in (self._stream, self._idx_stream):
            if stream is not None:
                stream.close()
        self._stream = None
        self._idx_stream = None

    def __enter__(self):
        return self.open()

    def __exit__(self, *exc):
        self.close()

    @property
    def footer(self):
        return self._footer

    @property
    def shard_id(self):
        return self._footer["shard"]

    @property
    def index(self):
        return self._footer["index"]

    @property
    def content_digest(self):
        return self._footer["digest"]

    def _load_footer(self):
        stream = self._stream
        stream.seek(0, os.SEEK_END)
        file_size = stream.tell()
        tail_start = _tail_start(file_size)
        stream.seek(tail_start + _FOOTER_LEN_SIZE)
        if _read_exact(stream, len(MAGIC)) != MAGIC:
            raise FrameError("bad tail magic")
        stream.seek(tail_start)
        (footer_length,) = struct.unpack("<Q", _read_exact(stream, _FOOTER_LEN_SIZE))
        footer_start = tail_start - footer_length
        if footer_length <= 0 or footer_start < len(MAGIC):
            raise FrameError("invalid footer length")
        stream.seek(footer_start)
        footer_bytes = _read_exact(stream, footer_length)
        try:
            footer = msgpack.unpackb(footer_bytes, raw=False)
        except Exception as exc:
            raise FrameError("footer is not valid MessagePack") from exc
        self._footer_bytes = footer_bytes
        self._footer = footer
        try:
            with open(f"{self.path}.sig", "rb") as sig_stream:
                self._signature = msgpack.unpackb(sig_stream.read(), raw=False)
        except FileNotFoundError as exc:
            raise SignatureError(f"missing signature sidecar: {self.path}.sig") from exc
        except Exception as exc:
            raise SignatureError("signature sidecar is corrupt") from exc

    def _verify_signature(self):
        footer = self._footer
        sig_record = self._signature
        for field in ("shard", "index"):
            if sig_record.get(field) != footer[field]:
                raise SignatureError(f"signature does not match footer field {field!r}")
        footer_digest = hashlib.sha256(self._footer_bytes).digest()
        if not hmac.compare_digest(sig_record.get("footer_digest", b""), footer_digest):
            raise SignatureError("signature is bound to a different footer")
        key = self.keychain.key(sig_record["key_id"])
        expected = hmac.new(key, self._footer_bytes, hashlib.sha256).digest()
        if not hmac.compare_digest(sig_record.get("sig", b""), expected):
            raise SignatureError("footer signature verification failed")
        self._key = key

    def record_count(self):
        return self._footer["records"]

    def _index_entry(self, record_index):
        footer = self._footer
        if not 0 <= record_index < footer["records"]:
            raise IndexError("record index out of range")
        if footer["index_entry_size"] != _INDEX_ENTRY.size:
            raise FrameError("unsupported index entry size")
        self._idx_stream.seek(record_index * _INDEX_ENTRY.size)
        offset, length, envelope_hash, entry_mac = _INDEX_ENTRY.unpack(
            _read_exact(self._idx_stream, _INDEX_ENTRY.size)
        )
        expected_mac = hmac.new(
            self._key,
            _INDEX_DOMAIN + struct.pack("<QQ", offset, length) + envelope_hash,
            hashlib.sha256,
        ).digest()
        if not hmac.compare_digest(entry_mac, expected_mac):
            raise SignatureError("index entry MAC verification failed")
        return offset, length, envelope_hash

    def verify_index_table(self):
        """Stream the full index table, checking every row MAC and digest."""
        footer = self._footer
        hasher = hashlib.sha256()
        for record_index in range(footer["records"]):
            position = record_index * _INDEX_ENTRY.size
            self._idx_stream.seek(position)
            raw = _read_exact(self._idx_stream, _INDEX_ENTRY.size)
            hasher.update(raw)
            offset, length, envelope_hash, entry_mac = _INDEX_ENTRY.unpack(raw)
            expected_mac = hmac.new(
                self._key,
                _INDEX_DOMAIN + struct.pack("<QQ", offset, length) + envelope_hash,
                hashlib.sha256,
            ).digest()
            if not hmac.compare_digest(entry_mac, expected_mac):
                raise SignatureError(f"index entry MAC failed at record {record_index}")
        if hasher.digest() != footer["index_digest"]:
            raise FrameError("index table digest does not match signed footer")
        return True

    def read_record(self, record_index):
        """Return ``(original, start, end, ordinal, source_shard, hash)``.

        One fixed width index row and one envelope named by it are read; the
        per-row MAC and envelope digest are checked first.
        """
        offset, length, envelope_hash = self._index_entry(record_index)
        self._stream.seek(offset)
        envelope_bytes = _read_exact(self._stream, length)
        if not hmac.compare_digest(hashlib.sha256(envelope_bytes).digest(), envelope_hash):
            raise FrameError("record digest does not match signed index entry")
        try:
            envelope = msgpack.unpackb(envelope_bytes, raw=False)
            original = envelope["b"]
            start = envelope["s"]
            end = envelope["e"]
            ordinal = envelope["ord"]
            source_shard = envelope["src"]
        except Exception as exc:
            raise FrameError("record envelope is corrupt") from exc
        return original, start, end, ordinal, source_shard, envelope_hash

    def deep_verify(self):
        """Stream every envelope once and recompute the content digest."""
        footer = self._footer
        stream = self._stream
        stream.seek(0, os.SEEK_END)
        tail_start = _tail_start(stream.tell())
        stream.seek(tail_start)
        (footer_length,) = struct.unpack("<Q", _read_exact(stream, _FOOTER_LEN_SIZE))
        content_end = tail_start - footer_length
        hasher = hashlib.sha256()
        stream.seek(0)
        remaining = content_end
        while remaining:
            chunk = stream.read(min(1024 * 1024, remaining))
            if not chunk:
                raise FrameError("truncated frame during deep verify")
            hasher.update(chunk)
            remaining -= len(chunk)
        if hasher.digest() != footer["digest"]:
            raise FrameError("content digest does not match signed footer")
        return True
