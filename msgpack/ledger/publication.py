"""Reopenable, reverse-lookupable signed ledger publications.

Publication directory layout:

``legacy/<shard_id>``
    Byte-for-byte archived copies of the physical legacy shards.
``shards/<index>-<id>.frame`` / ``.idx`` / ``.sig``
    Re-partitioned signed shards with independent identities and a hash
    chain.
``canonical/canonical.frame`` / ``.idx`` / ``.sig``
    The canonical new ledger in the same signed frame format.
``occurrences.msgpack`` plus signature
    Streaming log of every occurrence, its adoption ordinal and its place in
    both the legacy shards and the new frames.
``key-index.bin`` plus signature
    Per-key signed hash buckets enabling constant-memory reverse lookup.
``manifest.msgpack`` plus signature
    Adoption rule, exact totals, digests and locations of every artifact.
``status.msgpack`` plus signature
    ``building`` while work is in flight, ``sealed`` only after every other
    artifact and signature is durable.
``journal.msgpack`` and ``journal.msgpack.tail``
    Idempotent, signed delivery and acknowledgment history.

Offsets are never treated as identity: re-partitioning changes offsets,
while identity is the source shard id, the ordinal and the signed digest.
"""

import hashlib
import os
import shutil
import tempfile

import msgpack

from .errors import (
    FrameError,
    ManifestError,
    PublicationError,
    SignatureError,
)
from .frames import CANONICAL_SHARD, Keychain, ShardReader, ShardWriter
from .journal import Journal
from .key_index import (
    PARTITION_COUNT,
    KeyIndex,
    _bucket_for,
    merge_key_index,
)
from .legacy import ArchiveView, iter_legacy_shard
from .money import amount_cents, canonical_yuan_text
from .signed import load_signed, read_signed, sign_file, verify_signed_file, write_signed

FRAME_VERSION = 1
STATUS_BUILDING = "building"
STATUS_SEALED = "sealed"
RULE_LAST_WINS = "last-wins"
ZERO_DIGEST = b"\x00" * 32


class IOBudget:
    """Actual read accounting, including byte ranges touched per file."""

    def __init__(self):
        self.bytes_read = 0
        self.read_calls = 0
        self._intervals = {}

    def wrap(self, fileobj, label):
        return _CountedFile(fileobj, label, self)

    def record(self, label, start, length):
        if length <= 0:
            return
        self.bytes_read += length
        self._intervals.setdefault(label, []).append((start, start + length))

    def intervals(self, label):
        return list(self._intervals.get(label, ()))

    def was_read(self, label, start, end):
        for left, right in self._intervals.get(label, ()):
            if start < right and left < end:
                return True
        return False

    def assert_under(self, byte_limit):
        if self.bytes_read >= byte_limit:
            raise AssertionError(
                f"read {self.bytes_read} bytes, budget is strictly below {byte_limit}"
            )


class _CountedFile:
    def __init__(self, fileobj, label, budget):
        self.fileobj = fileobj
        self.label = label
        self.budget = budget

    def read(self, size=-1):
        start = self.fileobj.tell()
        data = self.fileobj.read(size)
        self.budget.read_calls += 1
        self.budget.record(self.label, start, len(data))
        return data

    def seek(self, offset, whence=os.SEEK_SET):
        return self.fileobj.seek(offset, whence)

    def tell(self):
        return self.fileobj.tell()

    def close(self):
        return self.fileobj.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class LookupResult:
    """Exact amount and the full evidence chain for one key."""

    def __init__(self, key, cents, yuan_text, adopted, occurrences, evidence):
        self.key = key
        self.cents = cents
        self.yuan_text = yuan_text
        self.adopted = adopted
        self.occurrences = occurrences
        self.evidence = evidence


class PublicationPaths:
    def __init__(self, root):
        self.root = root
        self.legacy_dir = os.path.join(root, "legacy")
        self.shard_dir = os.path.join(root, "shards")
        self.canonical_dir = os.path.join(root, "canonical")
        self.manifest = os.path.join(root, "manifest.msgpack")
        self.status = os.path.join(root, "status.msgpack")
        self.occurrence_log = os.path.join(root, "occurrences.msgpack")
        self.key_index = os.path.join(root, "key-index.bin")
        self.canonical_base = os.path.join(self.canonical_dir, "canonical")
        self.journal = os.path.join(root, "journal.msgpack")

    def shard_base(self, info):
        return os.path.join(self.root, info["file_base"])

    def legacy_file(self, shard_id):
        return os.path.join(self.legacy_dir, shard_id)


def _file_digest(path):
    hasher = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.digest()


class Publisher:
    """Builds a publication from ordered ``[(path, shard_id), ...]`` input."""

    def __init__(
        self,
        root,
        legacy_shards,
        signer,
        *,
        shard_target_bytes=64 * 1024 * 1024,
    ):
        self.root = root
        self.legacy_shards = list(legacy_shards)
        self.signer = signer
        self.shard_target_bytes = shard_target_bytes
        self.publication_id = self._deterministic_id()
        self.paths = PublicationPaths(root)

    def _deterministic_id(self):
        hasher = hashlib.sha256()
        for path, shard_id in self.legacy_shards:
            hasher.update(shard_id.encode("utf-8"))
            hasher.update(str(os.path.getsize(path)).encode("ascii"))
            hasher.update(_file_digest(path))
        return hasher.hexdigest()

    def _write_status(self, state):
        body = {
            "v": FRAME_VERSION,
            "publication_id": self.publication_id,
            "state": state,
        }
        write_signed(
            self.paths.status, msgpack.packb(body, use_bin_type=True), self.signer
        )

    def publish(self, journal, *, force_rebuild=False):
        """Publish idempotently; returns ``(sealed_event, already_delivered)``."""
        paths = self.paths
        if force_rebuild and os.path.isdir(paths.root):
            shutil.rmtree(paths.root)
        os.makedirs(paths.root, exist_ok=True)

        if self._is_complete_sealed_publication():
            status = load_signed(
                paths.status, Keychain([(self.signer.key_id, self.signer.key)])
            )
            if status.get("publication_id") != self.publication_id:
                raise PublicationError(
                    "a sealed publication for different inputs already exists"
                )
        else:
            self._write_status(STATUS_BUILDING)
            self._build()
            self._write_status(STATUS_SEALED)

        event_id = f"publication.sealed:{self.publication_id}"
        manifest_digest = verify_signed_file(
            paths.manifest, Keychain([(self.signer.key_id, self.signer.key)])
        )
        event, already = journal.deliver(
            event_id,
            {
                "type": "publication.sealed",
                "publication_id": self.publication_id,
                "manifest_digest": manifest_digest.hex(),
            },
        )
        return event, already

    def _is_complete_sealed_publication(self):
        paths = self.paths
        if not os.path.exists(paths.status) or not os.path.exists(f"{paths.status}.sig"):
            return False
        try:
            status = load_signed(
                paths.status, Keychain([(self.signer.key_id, self.signer.key)])
            )
        except SignatureError:
            return False
        if status.get("state") != STATUS_SEALED:
            return False
        required = [
            paths.manifest,
            f"{paths.manifest}.sig",
            f"{paths.canonical_base}.frame",
            f"{paths.canonical_base}.sig",
            paths.occurrence_log,
            f"{paths.occurrence_log}.sig",
            paths.key_index,
            f"{paths.key_index}.sig",
        ]
        return all(os.path.exists(path) for path in required)

    def _build(self):
        paths = self.paths
        for directory in (paths.legacy_dir, paths.shard_dir, paths.canonical_dir):
            os.makedirs(directory, exist_ok=True)

        source_infos = []
        archived = []
        for index, (source_path, shard_id) in enumerate(self.legacy_shards):
            destination = paths.legacy_file(shard_id)
            with open(source_path, "rb") as src, open(destination, "wb") as dst:
                shutil.copyfileobj(src, dst, length=1024 * 1024)
                dst.flush()
                os.fsync(dst.fileno())
            archived.append((destination, shard_id))
            source_infos.append(
                {
                    "shard": shard_id,
                    "index": index,
                    "size": os.path.getsize(destination),
                    "digest": _file_digest(destination),
                }
            )

        shard_infos, occurrence_count, adopted_ordinal, total_cents = self._pass_one(
            archived, source_infos
        )
        shard_files = {info["shard"]: info["file_base"] for info in shard_infos}
        (
            amount_rows,
            canonical_info,
            partition_dir,
            partition_paths,
        ) = self._write_canonical_and_spill(
            shard_files, source_infos, adopted_ordinal
        )
        key_index_info = merge_key_index(
            paths.key_index,
            partition_dir,
            partition_paths,
            adopted_ordinal,
            amount_rows,
            self.signer,
        )
        occurrence_digest = sign_file(paths.occurrence_log, self.signer)
        manifest = {
            "v": FRAME_VERSION,
            "publication_id": self.publication_id,
            "rule": RULE_LAST_WINS,
            "amount_encoding": {
                "cents": "exact integer cents",
                "yuan_text": "canonical fixed-point decimal yuan text, cent precision",
            },
            "sources": source_infos,
            "shards": shard_infos,
            "occurrence_log": {
                "file": os.path.basename(paths.occurrence_log),
                "digest": occurrence_digest,
                "records": occurrence_count,
            },
            "key_index": key_index_info,
            "canonical": canonical_info,
            "adopted": [
                {"key": key, "ordinal": ordinal}
                for key, ordinal in sorted(adopted_ordinal.items())
            ],
            "amounts": [
                {
                    "key": key,
                    "slot": amount_rows[key]["slot"],
                    "cents": amount_rows[key]["cents"],
                    "yuan": amount_rows[key]["yuan"],
                }
                for key in sorted(amount_rows)
            ],
            "total_cents": total_cents,
            "total_yuan": canonical_yuan_text(total_cents),
            "placement_note": "new shard placement is recorded per occurrence",
        }
        write_signed(
            paths.manifest, msgpack.packb(manifest, use_bin_type=True), self.signer
        )

    def _pass_one(self, archived, source_infos):
        paths = self.paths
        packer = msgpack.Packer(use_bin_type=True)
        occurrence_log = open(paths.occurrence_log + ".tmp", "wb")
        shard_infos = []
        parent = ZERO_DIGEST
        current_bytes = 0
        shard_seq = 0
        ordinal = 0
        adopted_ordinal = {}
        total_by_key = {}

        def open_writer(seq):
            shard_id = f"vol{seq:04d}"
            base = os.path.join(paths.shard_dir, f"{seq:04d}-{shard_id}")
            return shard_id, base, ShardWriter(base, shard_id, seq, parent, self.signer)

        shard_id, base, writer = open_writer(0)
        try:
            for source_index, (path, physical_id) in enumerate(archived):
                for occurrence in iter_legacy_shard(
                    path, physical_id, source_index, ordinal
                ):
                    writer.add_record(
                        occurrence.raw,
                        occurrence.offset,
                        occurrence.offset + occurrence.length,
                        occurrence.ordinal,
                        physical_id,
                    )
                    new_record = writer.record_count - 1
                    occurrence_log.write(
                        packer.pack(
                            {
                                "ord": occurrence.ordinal,
                                "key": occurrence.key,
                                "kind": occurrence.kind,
                                "cents": occurrence.cents,
                                "source_shard": occurrence.source_shard,
                                "source_index": occurrence.source_index,
                                "offset": occurrence.offset,
                                "length": occurrence.length,
                                "raw_digest": occurrence.raw_digest,
                                "new_shard": shard_id,
                                "new_record": new_record,
                            }
                        )
                    )
                    adopted_ordinal[occurrence.key] = occurrence.ordinal
                    total_by_key[occurrence.key] = occurrence.cents
                    current_bytes += occurrence.length
                    ordinal += 1
                    if current_bytes >= self.shard_target_bytes:
                        digest = writer.close()
                        shard_infos.append(self._shard_info(writer, base, parent, digest))
                        parent = digest
                        shard_seq += 1
                        shard_id, base, writer = open_writer(shard_seq)
                        current_bytes = 0
            digest = writer.close()
            shard_infos.append(self._shard_info(writer, base, parent, digest))
        finally:
            occurrence_log.flush()
            os.fsync(occurrence_log.fileno())
            occurrence_log.close()
        os.replace(paths.occurrence_log + ".tmp", paths.occurrence_log)
        total_cents = sum(total_by_key.values())
        return shard_infos, ordinal, adopted_ordinal, total_cents

    def _shard_info(self, writer, base, parent, digest):
        return {
            "shard": writer.shard_id,
            "index": writer.index,
            "file_base": os.path.relpath(base, self.paths.root),
            "records": writer.record_count,
            "parent": parent,
            "digest": digest,
        }

    def _write_canonical_and_spill(
        self, shard_files, source_infos, adopted_ordinal
    ):
        """One occurrence-log pass: canonical adopted rows + index spills."""
        paths = self.paths
        amount_rows = {}
        canonical_writer = ShardWriter(
            paths.canonical_base, CANONICAL_SHARD, 0, ZERO_DIGEST, self.signer
        )
        partition_dir = tempfile.mkdtemp(prefix="key-index-")
        partition_paths = [
            os.path.join(partition_dir, f"part-{index:02d}.mpk")
            for index in range(PARTITION_COUNT)
        ]
        packer = msgpack.Packer(use_bin_type=True)
        spill_streams = [open(part, "wb") for part in partition_paths]
        source_names = {info["shard"] for info in source_infos}
        slot = 0
        try:
            for row in self._stream_occurrences():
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
                spill_streams[_bucket_for(row["key"]) // PARTITION_COUNT].write(
                    packer.pack(compact)
                )
                if adopted_ordinal.get(row["key"]) == row["ord"]:
                    record = {
                        "k": row["key"],
                        "cents": row["cents"],
                        "yuan": canonical_yuan_text(row["cents"]),
                    }
                    packed = msgpack.packb(record, use_bin_type=True)
                    canonical_writer.add_record(packed, 0, len(packed), slot, CANONICAL_SHARD)
                    amount_rows[row["key"]] = {
                        "slot": slot,
                        "cents": row["cents"],
                        "yuan": record["yuan"],
                    }
                    slot += 1
        finally:
            for stream in spill_streams:
                stream.close()
        digest = canonical_writer.close()
        canonical_info = {
            "shard": CANONICAL_SHARD,
            "file_base": os.path.relpath(paths.canonical_base, paths.root),
            "digest": digest,
            "records": slot,
        }
        return amount_rows, canonical_info, partition_dir, partition_paths

    def _stream_occurrences(self):
        with open(self.paths.occurrence_log, "rb") as stream:
            unpacker = msgpack.Unpacker(stream, read_size=64 * 1024, raw=False)
            for row in unpacker:
                yield row


class Publication:
    """Verified, reopenable handle on a sealed publication."""

    def __init__(self, root, keychain, budget=None):
        self.paths = PublicationPaths(root)
        self.keychain = keychain
        self.budget = budget or IOBudget()
        self._manifest = None

    @classmethod
    def open(cls, root, keychain, budget=None):
        publication = cls(root, keychain, budget)
        publication._load_sealed()
        return publication

    def _open_counted(self, path, label):
        return self.budget.wrap(open(path, "rb"), label)

    def _shard_stream_factory(self, label):
        def factory(path):
            return self._open_counted(path, label)

        return factory

    def _open_shard(self, base, label):
        reader = ShardReader(base, self.keychain)
        reader.open(stream_factory=self._shard_stream_factory(label))
        # The signature sidecar is opened directly by ShardReader, outside
        # the metered stream, so account for it explicitly.  The footer and
        # every other read already flow through the counted stream.
        self.budget.record(f"{label}:sig", 0, os.path.getsize(f"{base}.sig"))
        return reader

    def _load_sealed(self):
        paths = self.paths
        if not os.path.exists(paths.status):
            raise PublicationError("publication has no status document (interrupted build?)")
        status = msgpack.unpackb(read_signed(paths.status, self.keychain), raw=False)
        if status.get("state") != STATUS_SEALED:
            raise PublicationError(
                f"publication is not fully signed and sealed: state={status.get('state')!r}"
            )
        required = [
            paths.manifest,
            f"{paths.manifest}.sig",
            f"{paths.canonical_base}.frame",
            f"{paths.canonical_base}.idx",
            f"{paths.canonical_base}.sig",
            paths.occurrence_log,
            f"{paths.occurrence_log}.sig",
            paths.key_index,
            f"{paths.key_index}.sig",
        ]
        for path in required:
            if not os.path.exists(path):
                raise PublicationError(f"sealed publication is missing artifact: {path}")
        self._manifest = msgpack.unpackb(
            read_signed(paths.manifest, self.keychain), raw=False
        )
        if self._manifest.get("rule") != RULE_LAST_WINS:
            raise ManifestError("unknown adoption rule in manifest")
        if status.get("publication_id") != self._manifest.get("publication_id"):
            raise ManifestError("status and manifest describe different publications")

    @property
    def manifest(self):
        return self._manifest

    def verify(self, *, deep=False):
        """Full cross-check of signatures, provenance and the adoption rule."""
        verify_signed_file(self.paths.manifest, self.keychain)
        verify_signed_file(self.paths.status, self.keychain)
        verify_signed_file(self.paths.occurrence_log, self.keychain)
        self._verify_sources_and_rule()
        self._verify_occurrence_log()
        self._verify_shards(deep=deep)
        self._verify_canonical(deep=deep)
        self._verify_key_index()
        return True

    def _verify_sources_and_rule(self):
        manifest = self._manifest
        archived = []
        for info in manifest["sources"]:
            path = self.paths.legacy_file(info["shard"])
            if not os.path.exists(path):
                raise ManifestError(f"archived source shard is missing: {info['shard']}")
            if os.path.getsize(path) != info["size"]:
                raise ManifestError(f"source shard size changed: {info['shard']}")
            if _file_digest(path) != info["digest"]:
                raise ManifestError(f"source shard digest mismatch: {info['shard']}")
            archived.append((path, info["shard"]))

        rebuilt = ArchiveView.parse(archived)
        adopted = {(row["key"], row["ordinal"]) for row in manifest["adopted"]}
        recomputed = {
            (key, occurrence.ordinal) for key, occurrence in rebuilt.adopted.items()
        }
        if adopted != recomputed:
            raise ManifestError("manifest adoption violates the last-wins rule")
        total = sum(row["cents"] for row in manifest["amounts"])
        if total != manifest["total_cents"]:
            raise ManifestError("manifest total does not match adopted amounts")
        if canonical_yuan_text(total) != manifest["total_yuan"]:
            raise ManifestError("canonical total text does not match cent total")
        amount_by_key = {row["key"]: row for row in manifest["amounts"]}
        for key, occurrence in rebuilt.adopted.items():
            row = amount_by_key[key]
            if row["cents"] != occurrence.cents:
                raise ManifestError("manifest amount does not match adopted occurrence")
            if row["yuan"] != canonical_yuan_text(occurrence.cents):
                raise ManifestError("manifest yuan text is not canonical")

    def _verify_occurrence_log(self):
        path = self.paths.occurrence_log
        if _file_digest(path) != self._manifest["occurrence_log"]["digest"]:
            raise ManifestError("occurrence log digest mismatch")
        count = 0
        last_ordinal = -1
        with open(path, "rb") as stream:
            unpacker = msgpack.Unpacker(stream, read_size=64 * 1024, raw=False)
            for row in unpacker:
                if row["ord"] != count:
                    raise ManifestError("occurrence log ordinals are not contiguous")
                basis = self._read_legacy(row["source_shard"], row["offset"], row["length"])
                if hashlib.sha256(basis).digest() != row["raw_digest"]:
                    raise ManifestError(
                        f"occurrence ordinal {row['ord']} has no basis in the source shard"
                    )
                record = msgpack.unpackb(basis, raw=False)
                if amount_cents(record["a"]) != row["cents"]:
                    raise ManifestError("occurrence amount does not match exact cents")
                last_ordinal = row["ord"]
                count += 1
        if count != self._manifest["occurrence_log"]["records"]:
            raise ManifestError("occurrence log record count mismatch")

    def _stream_occurrences(self):
        with open(self.paths.occurrence_log, "rb") as stream:
            unpacker = msgpack.Unpacker(stream, read_size=64 * 1024, raw=False)
            for row in unpacker:
                yield row

    def _verify_shards(self, deep):
        manifest = self._manifest
        parent = ZERO_DIGEST
        placement = {}
        occurrence_by_ordinal = {}
        for row in self._stream_occurrences():
            placement[row["ord"]] = (row["new_shard"], row["new_record"])
            occurrence_by_ordinal[row["ord"]] = row
        for info in manifest["shards"]:
            base = self.paths.shard_base(info)
            reader = self._open_shard(base, f"shard:{info['shard']}")
            try:
                footer = reader.footer
                if footer["shard"] != info["shard"] or footer["index"] != info["index"]:
                    raise SignatureError(f"shard identity mismatch: {info['shard']}")
                if footer["parent"] != parent or info["parent"] != parent:
                    raise SignatureError(f"shard hash chain broken at: {info['shard']}")
                if footer["digest"] != info["digest"]:
                    raise ManifestError(f"recorded shard digest mismatch: {info['shard']}")
                if footer["records"] != info["records"]:
                    raise ManifestError(f"record count mismatch: {info['shard']}")
                if deep:
                    reader.deep_verify()
                else:
                    reader.verify_index_table()
                for record_index in range(info["records"]):
                    try:
                        original, start, end, ordinal, source_shard, _ = reader.read_record(
                            record_index
                        )
                    except FrameError as exc:
                        raise ManifestError(
                            f"signed frame does not match the manifest: {info['shard']}"
                        ) from exc
                    if placement.get(ordinal) != (info["shard"], record_index):
                        raise ManifestError(
                            f"envelope placement contradicts manifest at ordinal {ordinal}"
                        )
                    row = occurrence_by_ordinal[ordinal]
                    if source_shard != row["source_shard"]:
                        raise ManifestError("envelope source shard contradicts manifest")
                    if start != row["offset"] or end != row["offset"] + row["length"]:
                        raise ManifestError("envelope offset claim contradicts manifest")
                    if hashlib.sha256(original).digest() != row["raw_digest"]:
                        raise ManifestError("envelope bytes contradict recorded digest")
            finally:
                reader.close()
            parent = info["digest"]

    def _verify_canonical(self, deep):
        manifest = self._manifest
        info = manifest["canonical"]
        base = os.path.join(self.paths.root, info["file_base"])
        reader = self._open_shard(base, "shard:canonical")
        try:
            if reader.content_digest != info["digest"]:
                raise ManifestError("canonical shard digest mismatch")
            if reader.record_count() != info["records"]:
                raise ManifestError("canonical record count mismatch")
            if deep:
                reader.deep_verify()
            else:
                reader.verify_index_table()
            amount_by_slot = {row["slot"]: row for row in manifest["amounts"]}
            for slot in range(info["records"]):
                try:
                    packed, _, _, ordinal, source, _ = reader.read_record(slot)
                except FrameError as exc:
                    raise ManifestError("canonical frame does not match the manifest") from exc
                if ordinal != slot or source != CANONICAL_SHARD:
                    raise ManifestError("canonical envelope identity mismatch")
                record = msgpack.unpackb(packed, raw=False)
                row = amount_by_slot[slot]
                if record["k"] != row["key"]:
                    raise ManifestError("canonical record key mismatch")
                if record["cents"] != row["cents"] or record["yuan"] != row["yuan"]:
                    raise ManifestError("canonical record amount mismatch")
        finally:
            reader.close()

    def _verify_key_index(self):
        index = KeyIndex(
            self.paths.key_index,
            self.keychain,
            self._signer_key_id(),
            budget=self.budget,
        )
        index.open()
        try:
            index.verify_whole()
            for row in self._manifest["amounts"]:
                found = index.lookup(row["key"])
                if found["cents"] != row["cents"] or found["slot"] != row["slot"]:
                    raise ManifestError("key index does not match manifest amounts")
        finally:
            index.close()

    def lookup(self, key):
        """Reverse lookup one key with only targeted, metered reads."""
        signer_key_id = self._signer_key_id()
        index = KeyIndex(
            self.paths.key_index, self.keychain, signer_key_id, budget=self.budget
        )
        index.open()
        try:
            row = index.lookup(key)
        finally:
            index.close()

        canonical_base = os.path.join(
            self.paths.root, self._manifest["canonical"]["file_base"]
        )
        canonical = self._open_shard(canonical_base, "shard:canonical")
        try:
            packed, _, _, _, _, _ = canonical.read_record(row["slot"])
        finally:
            canonical.close()
        record = msgpack.unpackb(packed, raw=False)
        if record["cents"] != row["cents"] or record["yuan"] != row["yuan"]:
            raise ManifestError("canonical amount contradicts the signed key index")

        adopted = row["adopted"]
        shard_base = os.path.join(self.paths.root, adopted["vol_file"])
        reader = self._open_shard(shard_base, f"shard:{adopted['vol']}")
        try:
            original, start, end, ordinal, source_shard, _ = reader.read_record(
                adopted["rec"]
            )
        finally:
            reader.close()
        if ordinal != adopted["ord"] or source_shard != adopted["src"]:
            raise ManifestError("adopted envelope provenance contradicts the key index")
        if hashlib.sha256(original).digest() != adopted["d"]:
            raise FrameError("adopted envelope failed its digest check")

        basis = self._read_legacy(adopted["src"], adopted["off"], adopted["len"])
        if hashlib.sha256(basis).digest() != adopted["d"]:
            raise ManifestError("adopted occurrence has no valid basis in the source shard")
        return LookupResult(
            key=key,
            cents=row["cents"],
            yuan_text=row["yuan"],
            adopted=adopted,
            occurrences=row["occurrences"],
            evidence=list(self.budget.intervals("keyindex")),
        )

    def _signer_key_id(self):
        with open(f"{self.paths.manifest}.sig", "rb") as stream:
            record = msgpack.unpackb(stream.read(), raw=False)
        return record["key_id"]

    def _read_legacy(self, shard_id, offset, length):
        label = f"legacy:{shard_id}"
        with self._open_counted(self.paths.legacy_file(shard_id), label) as stream:
            stream.seek(offset)
            data = stream.read(length)
        if len(data) != length:
            raise ManifestError(f"source shard {shard_id} cannot serve offset {offset}")
        return data

    def journal(self, signer):
        journal = Journal(self.paths.journal, signer)
        journal.replay()
        return journal
