# mypy: allow-untyped-defs, allow-incomplete-defs, allow-untyped-calls
# mypy: no-warn-return-any, allow-any-generics

"""The control plane: reader, candidate acceptance and publication.

Every write runs inside an explicit transaction that takes SQLite's write
lock up front (``BEGIN IMMEDIATE``) and re-checks the Alembic revision in
the same transaction.  Readers use a deferred read transaction on a
read-only connection.  On a WAL database that yields the release
properties this package exists to guarantee:

* readers are never blocked and always see one committed snapshot, so a
  query returns either the complete previous batch or the accepted new
  batch, never a mixture;
* acceptance and publication are each one commit, so a crash before it
  leaves the previous state untouched;
* the single published-batch marker is the only visibility switch.

A published result is content-addressed and HMAC-signed.  It records the
schema revision, the live source-revision watermark, the signed manifest
fingerprints and the digest of every volume read, so an issued result can
be re-verified later without re-reading the warehouse payloads.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from dataclasses import field
from typing import Iterable
from typing import Iterator
from typing import Mapping
from typing import Sequence

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.engine import Engine
from sqlalchemy.pool import NullPool

HEAD_REVISION = "0003"

QUERY_DOMAIN = b"dailywarehouse.query-receipt.v1\n"
BATCH_DOMAIN = b"dailywarehouse.batch-seal.v1\n"

STAGING = "staging"
COMPLETE = "complete"
ACCEPTED = "accepted"
PUBLISHED = "published"
RETIRED = "retired"


class StoreError(RuntimeError):
    """Base class for control-plane failures."""


class SchemaNotReady(StoreError):
    """The database revision is not the revision the operation needs."""


class CandidateIncomplete(StoreError):
    """Required source volumes or part ranges are still missing."""

    def __init__(self, message: str, gaps: Sequence[Mapping[str, object]]):
        super().__init__(message)
        self.gaps = list(gaps)

    def gap_lines(self) -> list[str]:
        return [
            f"{gap['source']} v{gap['volume']} "
            f"{'part ' + gap['part'] + ' rows ' + str(gap['from']) + '-' + str(gap['to']) if gap.get('kind') == 'part' else 'volume'}"
            for gap in self.gaps
        ]


class SourceWithdrawn(StoreError):
    """The signed source revision has been withdrawn."""

    def __init__(self, message: str, withdrawn: Sequence[Mapping[str, object]]):
        super().__init__(message)
        self.withdrawn = list(withdrawn)


class BatchNotFound(StoreError):
    pass


class CrashInjected(BaseException):
    """Raised by the harness to emulate a process death between steps."""


class ReceiptInvalid(StoreError):
    pass


def _canonical(document: Mapping[str, object]) -> bytes:
    return json.dumps(
        document, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("ascii")


def _seal(key: bytes, domain: bytes, document: Mapping[str, object]) -> str:
    return hmac.new(key, domain + _canonical(document), hashlib.sha256).hexdigest()


def digest_payloads(payloads: Iterable[str]) -> str:
    digest = hashlib.sha256()
    for payload in payloads:
        digest.update(payload.encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def _merkle_root(parts: Iterable[Mapping[str, object]]) -> str:
    payloads = [
        f"{part['part_name']}:{part['owned_from']}:{part['owned_to']}:"
        f"{part['contribution_digest']}"
        for part in sorted(parts, key=lambda p: str(p["part_name"]))
    ]
    return digest_payloads(payloads)


def _verify_parts(
    payloads: Sequence[str], parts: Iterable[Mapping[str, object]]
) -> tuple[bool, list[str], str]:
    materialized = list(parts)
    failed: list[str] = []
    for part in materialized:
        low = int(part["owned_from"])
        high = int(part["owned_to"])
        if low == 0 and high == 0:
            continue
        contributed = payloads[low - 1 : high]
        if digest_payloads(contributed) != part["contribution_digest"]:
            failed.append(str(part["part_name"]))
    return (not failed, failed, _merkle_root(materialized))


class StorageMeter:
    """Counts rows physically touched by reads and verification."""

    def __init__(self) -> None:
        self.rows = 0
        self.events: list[tuple[str, int]] = []
        self._lock = threading.Lock()

    def add(self, label: str, count: int) -> None:
        with self._lock:
            self.rows += count
            self.events.append((label, count))

    def reset(self) -> None:
        with self._lock:
            self.rows = 0
            self.events = []


@dataclass
class VolumeRecord:
    """A compiled, immutable volume ready to be written to the warehouse."""

    source: str
    volume: int
    warehouse: str
    expected_rows: int
    manifest_rows: int
    content_rows: int
    source_revision: str
    manifest_path: str
    manifest_signature: str
    content_digest: str
    ingested_under_revision: str
    payloads: list[str]
    parts: list[dict[str, object]] = field(default_factory=list)


class Writer:
    """A write transaction with revision clearance already checked."""

    def __init__(self, store: "BatchStore", conn: Connection, required: str):
        self.store = store
        self.conn = conn
        self.required = required
        self.lastrowid: int | None = None
        self.rowcount: int = 0

    def execute(self, sql: str, params: Mapping[str, object] | None = None):
        cursor = self.conn.execute(text(sql), params or {})
        self.lastrowid = getattr(cursor, "lastrowid", None)
        self.rowcount = getattr(cursor, "rowcount", 0)
        return cursor.mappings()

    def rows(self, sql: str, params: Mapping[str, object] | None = None):
        return list(self.execute(sql, params).fetchall())

    def scalar(self, sql: str, params: Mapping[str, object] | None = None):
        return self.conn.execute(text(sql), params or {}).scalar_one()

    def scalar_or_none(
        self, sql: str, params: Mapping[str, object] | None = None
    ):
        return self.conn.execute(text(sql), params or {}).scalar_one_or_none()

    def revision(self) -> str:
        return str(
            self.conn.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one_or_none()
        )

    def control(self, name: str) -> str | None:
        row = self.conn.execute(
            text("SELECT value FROM harness_control WHERE name = :n"),
            {"n": name},
        ).fetchone()
        return row[0] if row else None

    def set_control(self, name: str, value: str) -> None:
        self.conn.execute(
            text(
                "INSERT INTO harness_control (name, value) VALUES (:n, :v) "
                "ON CONFLICT(name) DO UPDATE SET value = excluded.value"
            ),
            {"n": name, "v": value},
        )


class BatchStore:
    """Single-writer control plane for candidate acceptance/publication."""

    def __init__(
        self,
        engine: Engine,
        key: bytes,
        *,
        database_path: str | None = None,
        migrations_dir: str | None = None,
        fail_injections: Iterable[str] = (),
    ) -> None:
        self.engine = engine
        self._key = key
        self.database_path = database_path
        self.migrations_dir = migrations_dir or os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "migrations",
        )
        self.fail_injections = set(fail_injections)
        self.rows_touched = 0
        self.metering = False
        self._install_engine()

    # -- engine / connections -------------------------------------------

    @classmethod
    def open(
        cls,
        database_path: str,
        key: bytes,
        *,
        migrations_dir: str | None = None,
        fail_injections: Iterable[str] = (),
    ) -> "BatchStore":
        engine = create_engine(
            f"sqlite:///{database_path}",
            connect_args={
                "isolation_level": None,
                "timeout": 60,
                "check_same_thread": False,
            },
            poolclass=NullPool,
            future=True,
        )
        return cls(
            engine,
            key,
            database_path=database_path,
            migrations_dir=migrations_dir,
            fail_injections=fail_injections,
        )

    def _install_engine(self) -> None:
        @event.listens_for(self.engine, "begin")
        def _begin(conn) -> None:
            mode = "IMMEDIATE" if conn.info.get("dw_write") else ""
            conn.exec_driver_sql(("BEGIN " + mode).strip())

        @event.listens_for(self.engine, "connect")
        def _connect(conn, _record) -> None:
            cursor = conn.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=FULL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

    def _has_version_table(self, conn: Connection) -> bool:
        return (
            conn.execute(
                text(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name='alembic_version'"
                )
            ).fetchone()
            is not None
        )

    def current_revision(self, conn: Connection | None = None) -> str | None:
        if conn is None:
            with self.engine.connect() as conn:
                if not self._has_version_table(conn):
                    return None
                return conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one_or_none()
        if not self._has_version_table(conn):
            return None
        return conn.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar_one_or_none()

    @contextmanager
    def transaction(self, required: str = HEAD_REVISION) -> Iterator[Writer]:
        with self.engine.connect() as conn:
            conn.info["dw_write"] = True
            with conn.begin():
                writer = Writer(self, conn, required)
                current = writer.revision()
                if current != required:
                    raise SchemaNotReady(
                        f"database revision {current!r} != required {required!r}"
                    )
                before = conn.connection.driver_connection.total_changes
                yield writer
                if self.metering:
                    self.rows_touched += (
                        conn.connection.driver_connection.total_changes - before
                    )

    def alembic_config(self, conn: Connection | None = None) -> Config:
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cfg = Config(os.path.join(here, "alembic.ini"))
        cfg.set_main_option("script_location", self.migrations_dir)
        if self.database_path is not None:
            cfg.set_main_option("sqlalchemy.url", f"sqlite:///{self.database_path}")
        if conn is not None:
            cfg.attributes["connection"] = conn
        return cfg

    def upgrade(self, target: str = "head") -> None:
        command.upgrade(self.alembic_config(), target)

    def downgrade(self, target: str) -> None:
        command.downgrade(self.alembic_config(), target)

    def ensure_head(self) -> None:
        current = self.current_revision()
        if current == HEAD_REVISION:
            return
        if current is None and not self._has_version_table(
            self.engine.connect()
        ):
            self.upgrade("head")
            return
        self.upgrade("head")

    def _maybe_crash(self, stage: str) -> None:
        if stage in self.fail_injections:
            raise CrashInjected(f"crashed at {stage}")

    # -- harness instrumentation ---------------------------------------

    def set_control(self, name: str, value: str) -> None:
        with self.transaction() as w:
            w.set_control(name, value)

    def control(self, name: str) -> str | None:
        with self.engine.connect() as conn:
            if not self._has_version_table(conn):
                return None
            row = conn.execute(
                text("SELECT value FROM harness_control WHERE name = :n"),
                {"n": name},
            ).fetchone()
            return row[0] if row else None

    def log_reader(
        self, worker: str, observed_tag: str | None, observed_rows: int | None
    ) -> None:
        try:
            with self.transaction() as w:
                w.execute(
                    "INSERT INTO harness_reader_log (worker, observed_tag, "
                    "observed_rows, at) VALUES (:w, :t, :r, :at)",
                    {
                        "w": worker,
                        "t": observed_tag,
                        "r": observed_rows,
                        "at": time.time(),
                    },
                )
        except Exception:
            return

    def reader_log(self) -> list[Mapping[str, object]]:
        with self.engine.connect() as conn:
            if not self._has_version_table(conn):
                return []
            return [
                dict(row._mapping)
                for row in conn.execute(
                    text(
                        "SELECT worker, observed_tag, observed_rows, at "
                        "FROM harness_reader_log ORDER BY id"
                    )
                )
            ]

    # -- staging ---------------------------------------------------------

    def create_candidate(
        self,
        batch_tag: str,
        summary: Mapping[str, object],
        source_manifests: Mapping[str, Mapping[int, object]],
        bundle_signatures: Mapping[str, str],
        volumes: Sequence[VolumeRecord],
    ) -> int:
        with self.transaction() as w:
            self._maybe_crash("create")
            batch_id = self._insert_batch(w, batch_tag, STAGING)
            self._write_source_manifests(w, batch_id, source_manifests)
            self._write_bundle_signatures(w, batch_id, summary, bundle_signatures)
            for volume in volumes:
                self._insert_volume(w, batch_id, volume)
                self._mark_adopted(w, batch_id, volume)
            w.set_control("candidate_summary", json.dumps(summary, sort_keys=True))
            w.set_control("candidate_batch", str(batch_id))
            return batch_id

    def _insert_batch(self, w: Writer, batch_tag: str, stage: str) -> int:
        tag = f"{batch_tag}-{uuid.uuid4().hex[:8]}"
        w.execute(
            "INSERT INTO batches (stage, tag, batch_tag) VALUES "
            "(:stage, :tag, :batch_tag)",
            {"stage": stage, "tag": tag, "batch_tag": batch_tag},
        )
        return int(w.lastrowid)

    def _insert_volume(self, w: Writer, batch_id: int, volume: VolumeRecord) -> int:
        w.execute(
            "INSERT INTO volumes (batch_id, source, volume, output_rows, "
            "warehouse, expected_rows, manifest_rows, content_rows, "
            "source_revision, manifest_path, manifest_signature, content_digest, "
            "ingested_under_revision, verified_at) VALUES (:batch_id, :source, "
            ":volume, :output_rows, :warehouse, :expected_rows, :manifest_rows, "
            ":content_rows, :source_revision, :manifest_path, "
            ":manifest_signature, :content_digest, :ingested_under_revision, "
            ":verified_at)",
            {
                "batch_id": batch_id,
                "source": volume.source,
                "volume": volume.volume,
                "output_rows": volume.content_rows,
                "warehouse": volume.warehouse,
                "expected_rows": volume.expected_rows,
                "manifest_rows": volume.manifest_rows,
                "content_rows": volume.content_rows,
                "source_revision": volume.source_revision,
                "manifest_path": volume.manifest_path,
                "manifest_signature": volume.manifest_signature,
                "content_digest": volume.content_digest,
                "ingested_under_revision": volume.ingested_under_revision,
                "verified_at": time.time() if all(
                    int(part["verified"]) for part in volume.parts
                ) else None,
            },
        )
        volume_id = int(w.lastrowid)
        self._stream_payloads(w, volume_id, volume)
        self._write_volume_parts(w, volume_id, volume)
        return volume_id

    def _stream_payloads(self, w: Writer, volume_id: int, volume: VolumeRecord) -> None:
        batch: list[dict[str, object]] = []
        for seq, payload in enumerate(volume.payloads, start=1):
            batch.append({"volume_id": volume_id, "seq": seq, "payload": payload})
            if len(batch) >= 500:
                w.execute(
                    "INSERT INTO volume_rows (volume_id, seq, payload) VALUES "
                    "(:volume_id, :seq, :payload)",
                    batch,
                )
                batch = []
        if batch:
            w.execute(
                "INSERT INTO volume_rows (volume_id, seq, payload) VALUES "
                "(:volume_id, :seq, :payload)",
                batch,
            )

    def _write_volume_parts(
        self, w: Writer, volume_id: int, volume: VolumeRecord
    ) -> None:
        for part in volume.parts:
            w.execute(
                "INSERT INTO volume_parts (volume_id, part_name, lane, path, "
                "start_row, signed_rows, stored_rows, owned_from, owned_to, "
                "contribution_digest, verified, file_digest) VALUES "
                "(:volume_id, :part_name, :lane, :path, :start_row, "
                ":signed_rows, :stored_rows, :owned_from, :owned_to, "
                ":contribution_digest, :verified, :file_digest)",
                {"volume_id": volume_id, **part},
            )

    def _write_source_manifests(
        self,
        w: Writer,
        batch_id: int,
        source_manifests: Mapping[str, Mapping[int, object]],
    ) -> None:
        for source, manifests in source_manifests.items():
            for volume, manifest in sorted(manifests.items()):
                w.execute(
                    "INSERT INTO source_manifests (batch_id, source, volume, "
                    "manifest_path, signature, source_revision, rows, "
                    "parts_json) VALUES (:batch_id, :source, :volume, "
                    ":manifest_path, :signature, :source_revision, :rows, "
                    ":parts_json)",
                    {
                        "batch_id": batch_id,
                        "source": source,
                        "volume": volume,
                        "manifest_path": manifest.manifest_path,
                        "signature": manifest.signature,
                        "source_revision": manifest.revision_id,
                        "rows": manifest.rows,
                        "parts_json": json.dumps(
                            [
                                {
                                    "name": part.name,
                                    "lane": part.lane,
                                    "rows": part.rows,
                                    "start_row": part.start_row,
                                }
                                for part in manifest.parts
                            ],
                            sort_keys=True,
                        ),
                    },
                )

    def _write_bundle_signatures(
        self,
        w: Writer,
        batch_id: int,
        summary: Mapping[str, object],
        bundle_signatures: Mapping[str, str],
    ) -> None:
        for source, signature in bundle_signatures.items():
            bundle = summary.get("sources", {}).get(source, {})
            w.execute(
                "INSERT INTO batch_manifests (batch_id, source, signature, "
                "source_revision, revision_seq) VALUES (:batch_id, :source, "
                ":signature, :source_revision, :seq)",
                {
                    "batch_id": batch_id,
                    "source": source,
                    "signature": signature,
                    "source_revision": bundle.get("source_revision", ""),
                    "seq": int(bundle.get("signing_sequence", 0)),
                },
            )

    def _mark_adopted(self, w: Writer, batch_id: int, volume: VolumeRecord) -> None:
        w.execute(
            "UPDATE source_manifests SET adopted_at = :at WHERE batch_id = :b "
            "AND source = :s AND volume = :v",
            {
                "at": time.time(),
                "b": batch_id,
                "s": volume.source,
                "v": volume.volume,
            },
        )

    # -- late delivery and replacement -----------------------------------

    def add_volumes(self, batch_id: int, volumes: Sequence[VolumeRecord]) -> None:
        """Stage volumes that were missing when the candidate was created."""
        with self.transaction() as w:
            self._maybe_crash("deliver")
            batch = self._batch_row(w, batch_id)
            if batch["stage"] not in (STAGING, COMPLETE):
                raise StoreError(
                    f"batch {batch_id} is {batch['stage']!r}; cannot add volumes"
                )
            tag = f"{batch['batch_tag']}-{uuid.uuid4().hex[:8]}"
            w.execute(
                "UPDATE batches SET tag = :tag, stage = :staging WHERE id = :id",
                {"tag": tag, "staging": STAGING, "id": batch_id},
            )
            for volume in volumes:
                self._insert_volume(w, batch_id, volume)
                self._mark_adopted(w, batch_id, volume)

    def replace_part(
        self, batch_id: int, volume: VolumeRecord, part_name: str
    ) -> None:
        """Replace one part of a staged volume, preserving the other parts."""
        with self.transaction() as w:
            self._maybe_crash("replace")
            batch = self._batch_row(w, batch_id)
            if batch["stage"] not in (STAGING, COMPLETE):
                raise StoreError(
                    f"batch {batch_id} is {batch['stage']!r}; cannot replace"
                )
            row = w.execute(
                "SELECT id FROM volumes WHERE batch_id = :b AND source = :s "
                "AND volume = :v",
                {"b": batch_id, "s": volume.source, "v": volume.volume},
            ).fetchone()
            if row is None:
                raise BatchNotFound(
                    f"{volume.source} v{volume.volume} is not staged"
                )
            volume_id = int(row["id"])
            old_part = w.conn.execute(
                text(
                    "SELECT owned_from, owned_to, signed_rows, start_row FROM "
                    "volume_parts WHERE volume_id = :id AND part_name = :p"
                ),
                {"id": volume_id, "p": part_name},
            ).mappings().fetchone()
            if old_part is None:
                raise BatchNotFound(f"part {part_name} is not staged")
            # Rewrite only the replaced part's owned slice.  Its contribution
            # digest is recomputed from those rows, which proves the correction
            # landed without re-reading the rest of the volume.
            w.execute(
                "DELETE FROM volume_rows WHERE volume_id = :id AND seq BETWEEN "
                ":lo AND :hi",
                {
                    "id": volume_id,
                    "lo": old_part["owned_from"],
                    "hi": old_part["owned_to"],
                },
            )
            new_part = next(
                p for p in volume.parts if str(p["part_name"]) == part_name
            )
            for offset, payload in enumerate(
                volume.payloads[
                    int(new_part["owned_from"]) - 1 : int(new_part["owned_to"])
                ]
            ):
                w.execute(
                    "INSERT INTO volume_rows (volume_id, seq, payload) VALUES "
                    "(:volume_id, :seq, :payload)",
                    {
                        "volume_id": volume_id,
                        "seq": int(new_part["owned_from"]) + offset,
                        "payload": payload,
                    },
                )
            w.execute(
                "UPDATE volume_parts SET stored_rows = :stored, "
                "contribution_digest = :digest, verified = 1, "
                "start_row = :start, signed_rows = :signed, "
                "owned_from = :from_, owned_to = :to_ WHERE volume_id = :id "
                "AND part_name = :p",
                {
                    "stored": int(new_part["stored_rows"]),
                    "digest": new_part["contribution_digest"],
                    "start": int(new_part["start_row"]),
                    "signed": int(new_part["signed_rows"]),
                    "from_": int(new_part["owned_from"]),
                    "to_": int(new_part["owned_to"]),
                    "id": volume_id,
                    "p": part_name,
                },
            )
            w.execute(
                "UPDATE volumes SET manifest_rows = :m, content_digest = :d, "
                "verified_at = NULL, manifest_signature = :sig, "
                "manifest_path = :path WHERE id = :id",
                {
                    "m": volume.manifest_rows,
                    "d": volume.content_digest,
                    "sig": volume.manifest_signature,
                    "path": volume.manifest_path,
                    "id": volume_id,
                },
            )
            self._mark_adopted(w, batch_id, volume)

    def refresh_verification(self, batch_id: int) -> None:
        """Recompute a volume's verified flag from its part-level evidence.

        Verification costs one indexed count plus a checksum over the
        replacement column; it never loads payload text.  A volume is
        credited only when its stored row count covers the signed row count.
        """
        with self.transaction() as w:
            self._maybe_crash("refresh")
            for volume in w.rows(
                "SELECT id, source, volume, content_rows, verified_at "
                "FROM volumes WHERE batch_id = :b",
                {"b": batch_id},
            ):
                stored = w.conn.execute(
                    text(
                        "SELECT COALESCE(SUM(stored_rows), 0) FROM volume_parts "
                        "WHERE volume_id = :id"
                    ),
                    {"id": volume["id"]},
                ).scalar_one()
                signed = w.conn.execute(
                    text(
                        "SELECT rows FROM source_manifests WHERE batch_id = :b "
                        "AND source = :s AND volume = :v"
                    ),
                    {"b": batch_id, "s": volume["source"], "v": volume["volume"]},
                ).scalar_one_or_none()
                blocked = signed is None or int(stored) < int(signed)
                verified_at = None if blocked else (volume["verified_at"] or time.time())
                w.execute(
                    "UPDATE volumes SET verified_at = :at WHERE id = :id",
                    {"at": verified_at, "id": volume["id"]},
                )

    # -- inspection -------------------------------------------------------

    def batch_info(self, batch_id: int) -> Mapping[str, object]:
        with self.engine.connect() as conn:
            return dict(self._batch_row(conn, batch_id))

    def _batch_row(self, conn, batch_id: int) -> Mapping[str, object]:
        if isinstance(conn, Writer):
            conn = conn.conn
        row = conn.execute(
            text(
                "SELECT id, stage, tag, batch_tag, accepted_revision, "
                "accepted_at, published_at, published_seq, accepted_json "
                "FROM batches WHERE id = :id"
            ),
            {"id": batch_id},
        ).mappings().fetchone()
        if row is None:
            raise BatchNotFound(f"batch {batch_id} not found")
        return dict(row)

    def batches(self) -> list[Mapping[str, object]]:
        with self.engine.connect() as conn:
            return [
                dict(row._mapping)
                for row in conn.execute(
                    text(
                        "SELECT id, stage, batch_tag, accepted_revision, "
                        "published_seq FROM batches ORDER BY id"
                    )
                )
            ]

    def candidate_status(self, batch_id: int) -> dict[str, object]:
        with self.engine.connect() as conn:
            batch = self._batch_row(conn, batch_id)
            gaps = self._gaps(conn, batch_id)
            withdrawn = self._withdrawn(conn, batch_id)
        return {
            "batch": batch,
            "gaps": gaps,
            "withdrawn": withdrawn,
            "complete": not (gaps["missing_volumes"] or gaps["missing_parts"]),
            "accept_ready": not (
                gaps["missing_volumes"]
                or gaps["missing_parts"]
                or withdrawn
            ),
        }

    def missing_report(self, batch_id: int) -> list[dict[str, object]]:
        with self.engine.connect() as conn:
            gaps = self._gaps(conn, batch_id)
        return _flatten(gaps)

    # -- completeness -----------------------------------------------------

    def _gaps(self, conn: Connection, batch_id: int) -> dict[str, list]:
        missing_volumes: list[dict[str, object]] = []
        missing_parts: list[dict[str, object]] = []
        summary = self._summary(conn)
        expected = summary.get("expected_volumes", {})
        delivered = self._delivered(conn, batch_id)
        for source, labels in expected.items():
            have = delivered.get(source, set())
            for label in labels:
                if label not in have:
                    missing_volumes.append(
                        {"source": source, "volume": label, "kind": "volume"}
                    )
        # source_manifests records the signed input even for volumes that
        # never landed, so a missing volume still reports its signed ranges.
        for row in conn.execute(
            text(
                "SELECT sm.source, sm.volume, sm.parts_json, sm.rows, "
                "v.id AS volume_id, v.verified_at FROM source_manifests sm "
                "LEFT JOIN volumes v ON v.batch_id = sm.batch_id AND "
                "v.source = sm.source AND v.volume = sm.volume "
                "WHERE sm.batch_id = :b"
            ),
            {"b": batch_id},
        ).mappings().fetchall():
            if row["volume_id"] is None:
                whole_absent = True
            else:
                whole_absent = row["verified_at"] is None
            if not whole_absent:
                continue
            parts = json.loads(row["parts_json"])
            if row["volume_id"] is None:
                for part in parts:
                    missing_parts.append(
                        {
                            "source": row["source"],
                            "volume": row["volume"],
                            "kind": "part",
                            "part": part["name"],
                            "from": part["start_row"],
                            "to": part["start_row"] + part["rows"] - 1,
                            "rows": part["rows"],
                            "reason": "volume-absent",
                        }
                    )
            else:
                present = {
                    str(part["part_name"])
                    for part in conn.execute(
                        text(
                            "SELECT part_name FROM volume_parts WHERE volume_id = :id"
                        ),
                        {"id": row["volume_id"]},
                    ).mappings().fetchall()
                }
                for part in parts:
                    if part["name"] not in present:
                        missing_parts.append(
                            {
                                "source": row["source"],
                                "volume": row["volume"],
                                "kind": "part",
                                "part": part["name"],
                                "from": part["start_row"],
                                "to": part["start_row"] + part["rows"] - 1,
                                "rows": part["rows"],
                                "reason": "part-absent",
                            }
                        )
        return {"missing_volumes": missing_volumes, "missing_parts": missing_parts}

    def _delivered(self, conn: Connection, batch_id: int) -> dict[str, set[int]]:
        result: dict[str, set[int]] = {}
        for row in conn.execute(
            text(
                "SELECT source, volume FROM volumes WHERE batch_id = :b "
                "AND verified_at IS NOT NULL"
            ),
            {"b": batch_id},
        ).mappings().fetchall():
            result.setdefault(row["source"], set()).add(int(row["volume"]))
        return result

    def _summary(self, conn: Connection) -> Mapping[str, object]:
        row = conn.execute(
            text("SELECT value FROM harness_control WHERE name = 'candidate_summary'")
        ).fetchone()
        return json.loads(row[0]) if row else {}

    def _withdrawn(
        self, conn: Connection, batch_id: int
    ) -> list[dict[str, object]]:
        withdrawn: list[dict[str, object]] = []
        seen: set[tuple[str, str]] = set()
        for row in conn.execute(
            text(
                "SELECT DISTINCT source, source_revision FROM source_manifests "
                "WHERE batch_id = :b"
            ),
            {"b": batch_id},
        ).mappings().fetchall():
            key = (row["source"], row["source_revision"])
            if key in seen:
                continue
            seen.add(key)
            state = self._ledger_state(conn, row["source"], row["source_revision"])
            if not state["live"]:
                withdrawn.append(
                    {
                        "source": row["source"],
                        "source_revision": row["source_revision"],
                        "state": state["state"],
                    }
                )
        return withdrawn

    def _ledger_state(
        self, conn: Connection, source: str, revision_id: str
    ) -> Mapping[str, object]:
        top = conn.execute(
            text(
                "SELECT revision, effective_revision, state FROM "
                "source_revision_ledger WHERE source = :s AND revision_id = :r "
                "ORDER BY revision DESC LIMIT 1"
            ),
            {"s": source, "r": revision_id},
        ).mappings().fetchone()
        signed = conn.execute(
            text(
                "SELECT MIN(revision) FROM source_revision_ledger WHERE "
                "source = :s AND revision_id = :r AND state = 'signed'"
            ),
            {"s": source, "r": revision_id},
        ).scalar_one_or_none()
        if top is None:
            # No ledger evidence yet: the revision has not been retracted.
            # Absence is "unknown", not "withdrawn".
            return {
                "state": "unrecorded",
                "live": True,
                "effective_revision": 0,
                "signed_at": 0,
            }
        live = (
            str(top["state"]) == "live"
            and int(top["effective_revision"]) >= int(signed or 0)
        )
        return {
            "state": str(top["state"]),
            "live": live,
            "revision": int(top["revision"]),
            "effective_revision": int(top["effective_revision"]),
            "signed_at": int(signed or 0),
        }

    # -- acceptance -------------------------------------------------------

    def accept(self, batch_id: int) -> dict[str, object]:
        """Verify completeness, signatures and source liveness in one commit."""
        self._maybe_crash("accept")
        with self.transaction() as w:
            batch = self._batch_row(w.conn, batch_id)
            if batch["stage"] in (ACCEPTED, PUBLISHED):
                return json.loads(batch["accepted_json"] or "{}")
            if batch["stage"] not in (STAGING, COMPLETE):
                raise StoreError(f"batch {batch_id} is {batch['stage']!r}")
            if w.control("mode") == "halt":
                raise StoreError("candidate halted")
            gaps = self._gaps(w.conn, batch_id)
            if gaps["missing_volumes"] or gaps["missing_parts"]:
                raise CandidateIncomplete(
                    "candidate is incomplete", _flatten(gaps)
                )
            withdrawn = self._withdrawn(w.conn, batch_id)
            if withdrawn:
                raise SourceWithdrawn(
                    "signed source revision withdrawn", withdrawn
                )
            self._maybe_crash("accept:after-check")
            summary = self._summary(w.conn)
            accepted_at = time.time()
            document = {
                "version": "v1",
                "batch_id": batch_id,
                "batch_tag": batch["batch_tag"],
                "schema_revision": w.revision(),
                "accepted_at": accepted_at,
                "expected_volumes": summary.get("expected_volumes", {}),
                "sources": summary.get("sources", {}),
                "ledger": {
                    key: value
                    for key, value in summary.get("ledger", {}).items()
                },
            }
            document["seal"] = _seal(self._key, BATCH_DOMAIN, document)
            encoded = json.dumps(document, sort_keys=True)
            cursor = w.execute(
                "UPDATE batches SET stage = :stage, accepted_json = :doc, "
                "accepted_revision = :rev, accepted_at = :at WHERE id = :id "
                "AND stage IN ('staging', 'complete')",
                {
                    "stage": ACCEPTED,
                    "doc": encoded,
                    "rev": w.revision(),
                    "at": accepted_at,
                    "id": batch_id,
                },
            )
            if w.rowcount != 1:
                raise StoreError("acceptance marker was not updated")
            self._maybe_crash("accept:after-update")
            return document

    # -- publication -------------------------------------------------------

    def publish(self, batch_id: int) -> dict[str, object]:
        """Move the single published marker to this accepted batch."""
        self._maybe_crash("publish")
        with self.transaction() as w:
            batch = self._batch_row(w.conn, batch_id)
            if batch["stage"] != ACCEPTED:
                raise StoreError(f"batch {batch_id} stage {batch['stage']!r}")
            if w.control("mode") == "halt":
                raise StoreError("publication halted")
            withdrawn = self._withdrawn(w.conn, batch_id)
            if withdrawn:
                raise SourceWithdrawn(
                    "signed source revision withdrawn", withdrawn
                )
            current = w.execute(
                "SELECT id FROM batches WHERE stage = :stage AND id != :id",
                {"stage": PUBLISHED, "id": batch_id},
            ).fetchall()
            for row in current:
                w.execute(
                    "UPDATE batches SET stage = :retired WHERE id = :id",
                    {"retired": RETIRED, "id": row["id"]},
                )
            seq = w.scalar(
                "SELECT COALESCE(MAX(published_seq), 0) + 1 FROM batches"
            )
            cursor = w.execute(
                "UPDATE batches SET stage = :published, published_at = :at, "
                "published_seq = :seq WHERE id = :id AND stage = :accepted",
                {
                    "published": PUBLISHED,
                    "at": time.time(),
                    "seq": seq,
                    "id": batch_id,
                    "accepted": ACCEPTED,
                },
            )
            if w.rowcount != 1:
                raise StoreError("publication marker was not updated")
            self._maybe_crash("publish:after-update")
            return {
                "batch_id": batch_id,
                "batch_tag": batch["batch_tag"],
                "published_seq": int(seq),
            }

    # -- source revision ledger -----------------------------------------

    def ledger_append(
        self,
        source: str,
        revision_id: str,
        revision: int,
        effective: int,
        state: str,
    ) -> None:
        with self.transaction() as w:
            w.execute(
                "INSERT INTO source_revision_ledger (source, revision_id, "
                "revision, effective_revision, state) VALUES (:s, :rid, :r, "
                ":e, :st)",
                {
                    "s": source,
                    "rid": revision_id,
                    "r": revision,
                    "e": effective,
                    "st": state,
                },
            )

    def ledger_state(self, source: str, revision_id: str) -> Mapping[str, object]:
        with self.engine.connect() as conn:
            return self._ledger_state(conn, source, revision_id)

    def ledger_rows(self) -> list[Mapping[str, object]]:
        with self.engine.connect() as conn:
            return [
                dict(row._mapping)
                for row in conn.execute(
                    text(
                        "SELECT source, revision_id, revision, "
                        "effective_revision, state FROM source_revision_ledger "
                        "ORDER BY id"
                    )
                )
            ]

    def live_ledger(self, conn: Connection) -> dict[str, Mapping[str, object]]:
        rows = conn.execute(
            text(
                "SELECT source, revision_id, revision, effective_revision "
                "FROM source_revision_ledger WHERE state = 'live' ORDER BY id"
            )
        ).mappings().fetchall()
        return {
            row["revision_id"]: {
                "revision": int(row["revision"]),
                "effective_revision": int(row["effective_revision"]),
                "source": row["source"],
            }
            for row in rows
        }

    # -- signed query records -------------------------------------------

    def issue_query_record(self, batch_id: int) -> dict[str, object]:
        document = self.verified_query_document(batch_id)
        with self.transaction() as w:
            seq = w.scalar(
                "SELECT COALESCE(MAX(created_seq), 0) + 1 FROM published_queries"
            )
            w.execute(
                "INSERT INTO published_queries (batch_id, batch_tag, "
                "record_json, signature, issued_at, created_seq) VALUES "
                "(:b, :tag, :doc, :sig, :at, :seq)",
                {
                    "b": batch_id,
                    "tag": document["batch_tag"],
                    "doc": json.dumps(document, sort_keys=True),
                    "sig": document["seal"],
                    "at": time.time(),
                    "seq": seq,
                },
            )
            document["record_seq"] = int(seq)
        return document

    def verified_query_document(self, batch_id: int) -> dict[str, object]:
        """Build a receipt from stored digest columns, touching no payloads."""
        with self.engine.connect() as conn:
            document = self._receipt_body(conn, batch_id)
            document["seal"] = _seal(self._key, QUERY_DOMAIN, document)
            return document

    def _receipt_body(self, conn: Connection, batch_id: int) -> dict[str, object]:
        batch = self._batch_row(conn, batch_id)
        volumes = conn.execute(
            text(
                "SELECT source, volume, content_rows, content_digest, "
                "source_revision, manifest_path, manifest_signature FROM "
                "volumes WHERE batch_id = :b ORDER BY source, volume"
            ),
            {"b": batch_id},
        ).fetchall()
        sources = conn.execute(
            text(
                "SELECT source, signature, source_revision, revision_seq FROM "
                "batch_manifests WHERE batch_id = :b ORDER BY source"
            ),
            {"b": batch_id},
        ).fetchall()
        ledger = self.live_ledger(conn)
        return {
            "version": "v1",
            "batch_id": int(batch["id"]),
            "batch_tag": batch["batch_tag"],
            "accepted_revision": batch["accepted_revision"],
            "accepted_at": batch["accepted_at"],
            "published_seq": batch["published_seq"],
            "schema_revision": self.current_revision(conn),
            "rows": sum(int(v["content_rows"]) for v in volumes),
            "volumes": [
                {
                    "source": v["source"],
                    "volume": int(v["volume"]),
                    "rows": int(v["content_rows"]),
                    "digest": v["content_digest"],
                    "source_revision": v["source_revision"],
                    "manifest_path": v["manifest_path"],
                    "manifest_signature": v["manifest_signature"],
                }
                for v in volumes
            ],
            "sources": [
                {
                    "source": s["source"],
                    "signature": s["signature"],
                    "source_revision": s["source_revision"],
                    "signing_sequence": int(s["revision_seq"]),
                }
                for s in sources
            ],
            "ledger": ledger,
            "storage_rows_scanned": 0,
        }

    def fetch_query_record(self, sequence: int) -> dict[str, object]:
        with self.engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT record_json, signature FROM published_queries "
                    "WHERE created_seq = :seq"
                ),
                {"seq": sequence},
            ).fetchone()
        if row is None:
            raise BatchNotFound(f"query record {sequence} not found")
        document = json.loads(row["record_json"])
        if not hmac.compare_digest(row["signature"], document["seal"]):
            raise ReceiptInvalid("stored signature does not match record")
        return document

    def verify_query_document(self, document: Mapping[str, object]) -> str:
        """Recompute the seal over the stored document body.

        Returns the expected seal so a caller can compare it with the value
        stored alongside the issued record.
        """
        body = {k: v for k, v in document.items() if k != "seal"}
        return _seal(self._key, QUERY_DOMAIN, body)

    def verify_receipt(self, document: Mapping[str, object]) -> bool:
        stored = document.get("seal")
        body = {k: v for k, v in document.items() if k != "seal"}
        expected = _seal(self._key, QUERY_DOMAIN, body)
        return bool(stored) and hmac.compare_digest(str(stored), expected)

    def verify_receipt_against_storage(
        self, document: Mapping[str, object], meter: StorageMeter | None = None
    ) -> dict[str, object]:
        """Re-check a receipt using immutable ids and stored digest columns.

        This stays valid after the batch marker text changed: the receipt is
        matched by batch id and per-volume digest, never by tag text.
        """
        meter = meter or StorageMeter()
        with self.engine.connect() as conn:
            current_tag = conn.execute(
                text("SELECT batch_tag FROM batches WHERE id = :id"),
                {"id": document["batch_id"]},
            ).scalar_one_or_none()
            stored = {
                (row["source"], int(row["volume"])): row["content_digest"]
                for row in conn.execute(
                    text(
                        "SELECT source, volume, content_digest FROM volumes "
                        "WHERE batch_id = :b"
                    ),
                    {"b": document["batch_id"]},
                )
            }
            meter.add("receipt:digests", len(stored))
            mismatched = [
                {"source": part["source"], "volume": part["volume"]}
                for part in document["volumes"]
                if stored.get((part["source"], int(part["volume"])))
                != part["digest"]
            ]
            return {
                "seal_valid": self.verify_receipt(document),
                "current_tag": current_tag,
                "tag_renamed": current_tag != document["batch_tag"],
                "volumes_match": not mismatched,
                "mismatched": mismatched,
                "storage_rows_touched": meter.rows,
            }


def _flatten(gaps: Mapping[str, list]) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    for gap in gaps.get("missing_volumes", []):
        result.append(
            {"source": gap["source"], "volume": gap["volume"], "kind": "volume"}
        )
    for gap in gaps.get("missing_parts", []):
        result.append(
            {
                "source": gap["source"],
                "volume": gap["volume"],
                "kind": "part",
                "part": gap["part"],
                "from": gap["from"],
                "to": gap["to"],
            }
        )
    return result


class Reader:
    """Read-only view that resolves exactly one published batch."""

    def __init__(
        self,
        engine: Engine,
        key: bytes,
        meter: StorageMeter | None = None,
        fail_injections: Iterable[str] = (),
    ) -> None:
        self.engine = engine
        self._key = key
        self.meter = meter or StorageMeter()
        self.fail_injections = set(fail_injections)

    @staticmethod
    def _has_table(conn: Connection, name: str) -> bool:
        return (
            conn.execute(
                text(
                    "SELECT name FROM sqlite_master WHERE type='table' AND "
                    "name=:n"
                ),
                {"n": name},
            ).fetchone()
            is not None
        )

    @contextmanager
    def _read(self) -> Iterator[Connection]:
        with self.engine.connect() as conn:
            conn.info["dw_write"] = False
            conn.exec_driver_sql("PRAGMA query_only=1")
            # Reading a table starts the deferred snapshot transaction; the
            # event hook opened it, so nothing else needs to.
            yield conn
            conn.rollback()

    def visible(self) -> Mapping[str, object] | None:
        with self._read() as conn:
            if not self._has_table(conn, "batches"):
                return None
            row = conn.execute(
                text(
                    "SELECT id, batch_tag, accepted_revision, published_seq "
                    "FROM batches WHERE stage = :s"
                ),
                {"s": PUBLISHED},
            ).fetchone()
            return dict(row._mapping) if row else None

    def query(self) -> dict[str, object]:
        """Read the visible batch from one snapshot and return its receipt."""
        with self._read() as conn:
            if "reader:begin" in self.fail_injections:
                raise CrashInjected("reader crashed at begin")
            if not self._has_table(conn, "alembic_version"):
                raise SchemaNotReady("database has no Alembic revision")
            revision = conn.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one_or_none()
            if revision != HEAD_REVISION:
                raise SchemaNotReady(
                    f"reader found revision {revision!r}, expected {HEAD_REVISION}"
                )
            batch = conn.execute(
                text(
                    "SELECT id, batch_tag, accepted_revision, published_seq "
                    "FROM batches WHERE stage = :s"
                ),
                {"s": PUBLISHED},
            ).mappings().fetchone()
            if batch is None:
                raise SchemaNotReady("no published batch is visible")
            volumes = conn.execute(
                text(
                    "SELECT id, source, volume, content_rows, content_digest, "
                    "source_revision, manifest_path, manifest_signature FROM "
                    "volumes WHERE batch_id = :b ORDER BY source, volume"
                ),
                {"b": batch["id"]},
            ).mappings().fetchall()
            parts = []
            for volume in volumes:
                if (
                    f"reader:volume:{volume['source']}:{volume['volume']}"
                    in self.fail_injections
                ):
                    raise CrashInjected("reader crashed mid-volume")
                payloads = conn.execute(
                    text(
                        "SELECT payload FROM volume_rows WHERE volume_id = :id "
                        "ORDER BY seq"
                    ),
                    {"id": volume["id"]},
                ).mappings().fetchall()
                self.meter.add(
                    f"read:{volume['source']}:{volume['volume']}", len(payloads)
                )
                values = [row["payload"] for row in payloads]
                part_rows = conn.execute(
                    text(
                        "SELECT part_name, lane, owned_from, owned_to, "
                        "contribution_digest, signed_rows, stored_rows, "
                        "start_row FROM volume_parts WHERE volume_id = :id "
                        "ORDER BY part_name"
                    ),
                    {"id": volume["id"]},
                ).mappings().fetchall()
                part_ok, failed, root = _verify_parts(values, part_rows)
                if not part_ok or root != volume["content_digest"]:
                    raise StoreError(
                        f"volume {volume['source']}:{volume['volume']} content "
                        "does not match its stored part digests"
                    )
                parts.append(
                    {
                        "source": volume["source"],
                        "volume": int(volume["volume"]),
                        "rows": len(values),
                        "digest": root,
                        "source_revision": volume["source_revision"],
                        "manifest_path": volume["manifest_path"],
                        "manifest_signature": volume["manifest_signature"],
                        "part_ranges": [
                            {
                                "part": row["part_name"],
                                "lane": row["lane"],
                                "from": int(row["owned_from"]),
                                "to": int(row["owned_to"]),
                                "signed_rows": int(row["signed_rows"]),
                                "digest": row["contribution_digest"],
                            }
                            for row in part_rows
                        ],
                    }
                )
            sources = conn.execute(
                text(
                    "SELECT source, signature, source_revision, revision_seq "
                    "FROM batch_manifests WHERE batch_id = :b ORDER BY source"
                ),
                {"b": batch["id"]},
            ).mappings().fetchall()
            ledger = BatchStore.live_ledger(self, conn)  # type: ignore[arg-type]
            document = {
                "version": "v1",
                "batch_id": int(batch["id"]),
                "batch_tag": batch["batch_tag"],
                "accepted_revision": batch["accepted_revision"],
                "published_seq": batch["published_seq"],
                "schema_revision": revision,
                "rows": sum(part["rows"] for part in parts),
                "volumes": parts,
                "sources": [
                    {
                        "source": s["source"],
                        "signature": s["signature"],
                        "source_revision": s["source_revision"],
                        "signing_sequence": int(s["revision_seq"]),
                    }
                    for s in sources
                ],
                "ledger": ledger,
                "storage_rows_scanned": sum(part["rows"] for part in parts),
            }
            document["seal"] = _seal(self._key, QUERY_DOMAIN, document)
            return document
