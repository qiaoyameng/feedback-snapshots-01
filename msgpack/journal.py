"""Append-only, signed MessagePack event journal with logical pagination.

The journal stores physical events as a stream of MessagePack records spread
over fixed-size *volume* files.  Every sealed volume carries a sidecar index
(random-access byte offsets) and a signed descriptor (HMAC over the SHA-256
digests) in an append-only manifest.

Pagination cursors are *logical*: they reference the signed volume descriptor
plus a record sequence number and the last delivered record id.  They never
contain physical byte offsets, so repacking or moving files cannot make a page
silently skip or duplicate a record -- the cursor either resumes against the
exact signed version it was created with or raises :class:`InvalidCursor`.
"""

import hashlib
import hmac
import os
import struct

import msgpack

MANIFEST_NAME = "manifest.mp"
# id(u64), seconds(i64), nanoseconds(u32), offset(u64), length(u32).
# Seconds and nanoseconds are stored separately, like the timestamp96 form, so
# pre-epoch and far-future instants never overflow a combined epoch integer.
ENTRY = struct.Struct(">QqIQI")
ENTRY_SIZE = ENTRY.size
_CURSOR_VERSION = 1
_DESCRIPTOR_KEYS = ("ordinal", "volume", "index", "records", "digest", "index_digest")


class JournalError(Exception):
    """Base class for journal errors."""


class InvalidCursor(JournalError):
    """The cursor does not match any signed, currently available volume."""


class TamperedArchive(JournalError):
    """A volume or index file does not match its signed digest."""


def _hmac(signing_key, body):
    return hmac.new(signing_key, body, hashlib.sha256).digest()


def _descriptor_body(ordinal, volume_name, index_name, record_count, digest, index_digest):
    # Fixed key order: the packed bytes are the canonical signed payload.
    return msgpack.packb(
        {
            "ordinal": ordinal,
            "volume": volume_name,
            "index": index_name,
            "records": record_count,
            "digest": digest,
            "index_digest": index_digest,
        }
    )


def _pack_descriptor(body, signature):
    descriptor = msgpack.unpackb(body)
    descriptor["sig"] = signature
    return msgpack.packb(descriptor)


def _read_frames(path):
    with open(path, "rb") as manifest_file:
        raw = manifest_file.read()
    unpacker = msgpack.Unpacker(None, max_buffer_size=max(len(raw), 1))
    unpacker.feed(raw)
    return list(unpacker)


class Volume:
    """A sealed, signed volume and its sidecar index."""

    def __init__(self, descriptor, signing_key, directory):
        body = {key: descriptor[key] for key in _DESCRIPTOR_KEYS}
        signature = descriptor["sig"]
        expected = _hmac(signing_key, msgpack.packb(body))
        if not hmac.compare_digest(signature, expected):
            raise TamperedArchive("bad descriptor signature for volume %r" % body["volume"])
        self.ordinal = body["ordinal"]
        self.volume_name = body["volume"]
        self.index_name = body["index"]
        self.records = body["records"]
        self.digest = body["digest"]
        self.index_digest = body["index_digest"]
        self.signature = signature
        self.directory = directory

    @property
    def volume_path(self):
        return os.path.join(self.directory, self.volume_name)

    @property
    def index_path(self):
        return os.path.join(self.directory, self.index_name)

    def verify(self):
        """Hash the volume and index and compare with the signed digests."""
        volume_digest = hashlib.sha256()
        with open(self.volume_path, "rb") as volume_file:
            for chunk in iter(lambda: volume_file.read(1024 * 1024), b""):
                volume_digest.update(chunk)
        if not hmac.compare_digest(volume_digest.digest(), self.digest):
            raise TamperedArchive("volume %r failed digest check" % self.volume_name)

        index_digest = hashlib.sha256()
        with open(self.index_path, "rb") as index_file:
            for chunk in iter(lambda: index_file.read(1024 * 1024), b""):
                index_digest.update(chunk)
        if not hmac.compare_digest(index_digest.digest(), self.index_digest):
            raise TamperedArchive("index %r failed digest check" % self.index_name)


class Archive:
    """Reader for a signed journal archive."""

    def __init__(self, directory, signing_key):
        self.directory = directory
        self._signing_key = bytes(signing_key)
        self._volumes = {}
        self._manifest_path = os.path.join(directory, MANIFEST_NAME)
        self.reload_manifest()

    def reload_manifest(self):
        descriptors = _read_frames(self._manifest_path)
        volumes = {}
        for descriptor in descriptors:
            volume = Volume(descriptor, self._signing_key, self.directory)
            volumes[volume.ordinal] = volume
        self._volumes = volumes
        return self

    def volumes(self):
        return [self._volumes[ordinal] for ordinal in sorted(self._volumes)]

    def total_count(self):
        """Total physical record count from signed metadata; no volume reads."""
        return sum(volume.records for volume in self.volumes())

    def verify(self):
        for volume in self.volumes():
            volume.verify()

    def first_cursor(self):
        if not self._volumes:
            raise InvalidCursor("archive has no volumes")
        first = self._volumes[min(self._volumes)]
        return encode_cursor(first.ordinal, 0, -1, first.signature)

    def _volume_for_cursor(self, cursor):
        volume = self._volumes.get(cursor["ord"])
        if volume is None or not hmac.compare_digest(volume.signature, cursor["sig"]):
            raise InvalidCursor("cursor refers to a volume version not in this archive")
        return volume

    def read_page(self, cursor_token, page_size, account=None, opener=open):
        """Return ``(records, next_cursor)``.

        Only the volumes actually visited are opened, and each record is read
        through its sidecar index entry -- never by scanning earlier volumes.
        The cursor always advances over the global physical stream, so account
        filtering never skips or duplicates a record.
        """
        if page_size <= 0:
            raise ValueError("page_size must be positive")
        cursor = decode_cursor(cursor_token)
        result = []
        ordinal = cursor["ord"]
        sequence = cursor["seq"]
        last_id = cursor["after"]

        volume = self._volume_for_cursor(cursor)
        volume_file = opener(volume.volume_path, "rb")
        index_file = opener(volume.index_path, "rb")
        actual_size = os.path.getsize(volume.volume_path)
        try:
            while len(result) < page_size:
                if sequence >= volume.records:
                    # Move to the successor volume, if a signed one exists.
                    next_volume = self._volumes.get(ordinal + 1)
                    if next_volume is None:
                        break
                    volume_file.close()
                    index_file.close()
                    volume = next_volume
                    ordinal = volume.ordinal
                    sequence = 0
                    volume_file = opener(volume.volume_path, "rb")
                    index_file = opener(volume.index_path, "rb")
                    actual_size = os.path.getsize(volume.volume_path)
                    continue

                index_file.seek(sequence * ENTRY_SIZE)
                entry = index_file.read(ENTRY_SIZE)
                if len(entry) != ENTRY_SIZE:
                    raise TamperedArchive("truncated index %r" % volume.index_name)
                record_id, _seconds, _nanos, offset, length = ENTRY.unpack(entry)
                if offset + length > actual_size or record_id <= last_id:
                    raise TamperedArchive(
                        "index entry outside signed stream in %r" % volume.index_name
                    )

                volume_file.seek(offset)
                payload = volume_file.read(length)
                if len(payload) != length:
                    raise TamperedArchive("truncated volume %r" % volume.volume_name)
                record = msgpack.unpackb(payload)
                sequence += 1
                last_id = record_id
                if account is None or record.get("account") == account:
                    result.append(record)
        finally:
            volume_file.close()
            index_file.close()

        next_token = encode_cursor(ordinal, sequence, last_id, volume.signature)
        return result, next_token

    def scan_ids(self, account=None):
        """Independent high-precision id channel over the physical stream."""
        ids = []
        token = self.first_cursor()
        while True:
            records, token = self.read_page(token, 256, account=account)
            if not records:
                return ids
            ids.extend(record["id"] for record in records)


class JournalWriter:
    """Append-only writer that seals signed, indexed volumes."""

    def __init__(self, directory, signing_key, volume_size=64 * 1024 * 1024):
        self.directory = directory
        os.makedirs(directory, exist_ok=True)
        self._signing_key = bytes(signing_key)
        self._volume_size = volume_size
        self._manifest_path = os.path.join(directory, MANIFEST_NAME)
        self._next_ordinal = 0
        self._next_id = 0
        self._open_volume()
        if os.path.exists(self._manifest_path):
            descriptors = _read_frames(self._manifest_path)
            if descriptors:
                self._next_ordinal = max(item["ordinal"] for item in descriptors) + 1
                self._next_id = self._scan_max_id() + 1

    def _scan_max_id(self):
        max_id = -1
        for descriptor in _read_frames(self._manifest_path):
            index_path = os.path.join(self.directory, descriptor["index"])
            with open(index_path, "rb") as index_file:
                while True:
                    entry = index_file.read(ENTRY_SIZE)
                    if not entry:
                        break
                    record_id = ENTRY.unpack(entry)[0]
                    max_id = max(max_id, record_id)
        return max_id

    def _open_volume(self):
        self._volume_file = None
        self._index_entries = []
        self._volume_hasher = hashlib.sha256()
        self._index_hasher = hashlib.sha256()
        self._volume_offset = 0
        self._volume_records = 0

    def append(self, time, account, amount):
        """Append a physical event and return its globally unique id."""
        if self._volume_file is None:
            name = "vol-%08d.mp" % self._next_ordinal
            self._volume_path = os.path.join(self.directory, name)
            self._index_name = "vol-%08d.idx" % self._next_ordinal
            self._index_path = os.path.join(self.directory, self._index_name)
            self._volume_name = name
            self._volume_file = open(self._volume_path, "wb")

        record_id = self._next_id
        record = {
            "id": record_id,
            "time": time,
            "account": account,
            "amount": amount,
        }
        payload = msgpack.packb(record)
        self._volume_file.write(payload)
        self._volume_hasher.update(payload)
        entry = ENTRY.pack(
            record_id, time.seconds, time.nanoseconds, self._volume_offset, len(payload)
        )
        self._index_entries.append(entry)
        self._index_hasher.update(entry)
        self._volume_offset += len(payload)
        self._volume_records += 1
        self._next_id += 1

        if self._volume_offset >= self._volume_size:
            self.seal_volume()
        return record_id

    def seal_volume(self):
        if self._volume_file is None:
            return
        self._volume_file.close()
        with open(self._index_path, "wb") as index_file:
            for entry in self._index_entries:
                index_file.write(entry)

        body = _descriptor_body(
            self._next_ordinal,
            self._volume_name,
            self._index_name,
            self._volume_records,
            self._volume_hasher.digest(),
            self._index_hasher.digest(),
        )
        signature = _hmac(self._signing_key, body)
        with open(self._manifest_path, "ab") as manifest_file:
            manifest_file.write(_pack_descriptor(body, signature))
        self._next_ordinal += 1
        self._open_volume()

    def close(self):
        self.seal_volume()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()


def encode_cursor(ordinal, sequence, last_id, signature):
    return msgpack.packb(
        {
            "v": _CURSOR_VERSION,
            "ord": ordinal,
            "seq": sequence,
            "after": last_id,
            "sig": signature,
        }
    )


def decode_cursor(token):
    cursor = msgpack.unpackb(token)
    if cursor.get("v") != _CURSOR_VERSION:
        raise InvalidCursor("unsupported cursor version")
    for key in ("ord", "seq", "after", "sig"):
        if key not in cursor:
            raise InvalidCursor("cursor missing %r" % key)
    return cursor
