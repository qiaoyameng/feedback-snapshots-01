"""Durable storage for the supplier batch importer.

All state lives in one SQLite database accessed through ``sqlite_utils``. The
critical invariant is enforced in :meth:`BatchStore.commit_confirmation`:
business landing rows, the processing receipt, the block state and the
delivery record are written inside a single ``Database.atomic()`` block, so
business rows and their receipt are confirmed together.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlite_utils import Database

from .bundle import canonical_json


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


def receipt_id_for(file_id: str, version: str, block_id: str, digest: str) -> str:
    import hashlib

    raw = f"{file_id}|{version}|{block_id}|{digest}".encode("utf-8")
    return "RCP-" + hashlib.sha256(raw).hexdigest()[:20]


SCHEMA_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS sb_files (
        file_id TEXT PRIMARY KEY,
        path TEXT NOT NULL,
        published_version TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sb_versions (
        file_id TEXT NOT NULL,
        version TEXT NOT NULL,
        path TEXT NOT NULL,
        block_order TEXT NOT NULL,
        expected_digests TEXT NOT NULL,
        manifest_digest TEXT,
        status TEXT NOT NULL DEFAULT 'open',
        created_at TEXT NOT NULL,
        completed_at TEXT,
        published_at TEXT,
        PRIMARY KEY (file_id, version)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sb_blocks (
        file_id TEXT NOT NULL,
        version TEXT NOT NULL,
        block_id TEXT NOT NULL,
        expected_digest TEXT,
        received_digest TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        attempts INTEGER NOT NULL DEFAULT 0,
        last_error TEXT,
        last_receipt_id TEXT,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (file_id, version, block_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sb_content_blobs (
        digest TEXT PRIMARY KEY,
        payload_json TEXT NOT NULL,
        raw_path TEXT,
        first_file_id TEXT,
        first_version TEXT,
        first_block_id TEXT,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sb_deliveries (
        delivery_id TEXT PRIMARY KEY,
        file_id TEXT NOT NULL,
        version TEXT NOT NULL,
        block_id TEXT NOT NULL,
        digest TEXT,
        matches_manifest INTEGER NOT NULL,
        outcome TEXT NOT NULL,
        receipt_id TEXT,
        error TEXT,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sb_receipts (
        receipt_id TEXT PRIMARY KEY,
        file_id TEXT NOT NULL,
        version TEXT NOT NULL,
        block_id TEXT NOT NULL,
        digest TEXT NOT NULL,
        action TEXT NOT NULL,
        source_receipt_id TEXT,
        row_count INTEGER NOT NULL DEFAULT 0,
        row_keys_json TEXT NOT NULL DEFAULT '[]',
        note TEXT,
        created_at TEXT NOT NULL,
        UNIQUE (file_id, version, block_id, digest)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sb_item_landing (
        file_id TEXT NOT NULL,
        version TEXT NOT NULL,
        block_id TEXT NOT NULL,
        receipt_id TEXT NOT NULL,
        item_key TEXT NOT NULL,
        name TEXT,
        price REAL,
        qty INTEGER,
        row_json TEXT NOT NULL,
        change_type TEXT NOT NULL,
        PRIMARY KEY (file_id, version, block_id, item_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sb_pending_records (
        pending_id TEXT PRIMARY KEY,
        file_id TEXT NOT NULL,
        version TEXT NOT NULL,
        block_id TEXT NOT NULL,
        digest TEXT,
        original_payload_json TEXT NOT NULL,
        bad_field TEXT,
        bad_value TEXT,
        error TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        created_at TEXT NOT NULL,
        resolved_at TEXT,
        resolved_receipt_id TEXT,
        UNIQUE (file_id, version, block_id, digest)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sb_recovery_events (
        event_id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL,
        file_id TEXT,
        version TEXT,
        block_id TEXT,
        receipt_id TEXT,
        kind TEXT NOT NULL,
        detail TEXT,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sb_publish_events (
        event_id TEXT PRIMARY KEY,
        file_id TEXT NOT NULL,
        from_version TEXT,
        to_version TEXT NOT NULL,
        changes_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sb_publish_changes (
        event_id TEXT NOT NULL,
        file_id TEXT NOT NULL,
        from_version TEXT,
        to_version TEXT NOT NULL,
        item_key TEXT NOT NULL,
        change_kind TEXT NOT NULL,
        category TEXT NOT NULL,
        receipt_id TEXT,
        before_json TEXT,
        after_json TEXT,
        PRIMARY KEY (event_id, item_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS supplier_items (
        pub_file_id TEXT NOT NULL,
        sku TEXT NOT NULL,
        name TEXT,
        price REAL,
        qty INTEGER,
        pub_version TEXT NOT NULL,
        pub_block_id TEXT NOT NULL,
        pub_digest TEXT NOT NULL,
        origin_receipt_id TEXT NOT NULL,
        reused INTEGER NOT NULL DEFAULT 0,
        published_at TEXT NOT NULL,
        PRIMARY KEY (pub_file_id, sku)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sb_receipts_coord ON sb_receipts(file_id, version, block_id)",
    "CREATE INDEX IF NOT EXISTS idx_sb_deliveries_coord ON sb_deliveries(file_id, version, block_id)",
    "CREATE INDEX IF NOT EXISTS idx_sb_pending_status ON sb_pending_records(status)",
]


class BatchStore:
    """SQLite persistence and atomic confirmation operations."""

    def __init__(self, db_path: str | Path, archive_dir: str | Path):
        self.db_path = Path(db_path)
        self.archive_dir = Path(archive_dir)
        self.original_dir = self.archive_dir / "originals"
        self.blob_dir = self.archive_dir / "blobs"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.original_dir.mkdir(parents=True, exist_ok=True)
        self.blob_dir.mkdir(parents=True, exist_ok=True)
        self.db = Database(str(self.db_path))
        for statement in SCHEMA_STATEMENTS:
            self.db.execute(statement)
        self.db.conn.commit()

    def close(self) -> None:
        self.db.close()

    # -- query helpers -----------------------------------------------------

    def _dicts(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        cursor = self.db.execute(sql, params)
        columns = [description[0] for description in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]

    def _one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        rows = self._dicts(sql, params)
        return rows[0] if rows else None

    # -- archive / content blobs -------------------------------------------

    def archive_original_file(
        self, file_id: str, version: str, filename: str, data: bytes
    ) -> Path:
        safe_name = Path(filename).name or "import.json"
        target_dir = self.original_dir / file_id / version
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / safe_name
        target.write_bytes(data)
        return target

    def store_blob(
        self,
        digest: str,
        payload: Any,
        origin: tuple[str | None, str | None, str | None] | None = None,
    ) -> Path:
        raw = canonical_json(payload).encode("utf-8")
        target = self.blob_dir / f"{digest}.json"
        if not target.exists():
            target.write_bytes(raw)
        existing = self._one(
            "SELECT digest FROM sb_content_blobs WHERE digest = ?", (digest,)
        )
        if existing is None:
            file_id, version, block_id = (
                origin if origin is not None else (None, None, None)
            )
            self.db.execute(
                """
                INSERT INTO sb_content_blobs
                    (digest, payload_json, raw_path, first_file_id, first_version,
                     first_block_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    digest,
                    canonical_json(payload),
                    str(target),
                    file_id,
                    version,
                    block_id,
                    utcnow(),
                ),
            )
            self.db.conn.commit()
        return target

    def load_blob_payload(self, digest: str) -> Any:
        row = self._one(
            "SELECT payload_json FROM sb_content_blobs WHERE digest = ?", (digest,)
        )
        if row is None:
            path = self.blob_dir / f"{digest}.json"
            if path.exists():
                return json.loads(path.read_text(encoding="utf-8"))
            raise KeyError(f"no preserved content blob for digest {digest[:12]}")
        return json.loads(row["payload_json"])

    # -- registry ----------------------------------------------------------

    def upsert_file(self, file_id: str, path: str) -> None:
        now = utcnow()
        self.db.execute(
            """
            INSERT INTO sb_files (file_id, path, published_version, created_at, updated_at)
            VALUES (?, ?, NULL, ?, ?)
            ON CONFLICT(file_id) DO UPDATE SET path = excluded.path, updated_at = excluded.updated_at
            """,
            (file_id, path, now, now),
        )
        self.db.conn.commit()

    def register_version(
        self,
        file_id: str,
        version: str,
        path: str,
        block_order: list[str],
        expected_digests: dict[str, str],
        manifest_digest: str | None = None,
    ) -> None:
        now = utcnow()
        self.db.execute(
            """
            INSERT INTO sb_versions
                (file_id, version, path, block_order, expected_digests,
                 manifest_digest, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 'open', ?)
            ON CONFLICT(file_id, version) DO UPDATE SET
                path = excluded.path,
                block_order = excluded.block_order,
                expected_digests = excluded.expected_digests,
                manifest_digest = excluded.manifest_digest
            """,
            (
                file_id,
                version,
                path,
                json.dumps(block_order, ensure_ascii=False),
                json.dumps(expected_digests, ensure_ascii=False, sort_keys=True),
                manifest_digest,
                now,
            ),
        )
        for block_id in block_order:
            self.db.execute(
                """
                INSERT INTO sb_blocks
                    (file_id, version, block_id, expected_digest, received_digest,
                     status, attempts, last_error, last_receipt_id, updated_at)
                VALUES (?, ?, ?, ?, NULL, 'pending', 0, NULL, NULL, ?)
                ON CONFLICT(file_id, version, block_id) DO UPDATE SET
                    expected_digest = excluded.expected_digest
                """,
                (file_id, version, block_id, expected_digests.get(block_id), now),
            )
        self.db.conn.commit()

    def ensure_slot(
        self,
        file_id: str,
        version: str,
        block_id: str,
        expected_digest: str | None,
    ) -> None:
        now = utcnow()
        self.db.execute(
            """
            INSERT INTO sb_files (file_id, path, published_version, created_at, updated_at)
            VALUES (?, ?, NULL, ?, ?)
            ON CONFLICT(file_id) DO UPDATE SET updated_at = excluded.updated_at
            """,
            (file_id, f"<block:{file_id}/{version}>", now, now),
        )
        self.db.execute(
            """
            INSERT INTO sb_versions
                (file_id, version, path, block_order, expected_digests, status, created_at)
            VALUES (?, ?, ?, ?, ?, 'open', ?)
            ON CONFLICT(file_id, version) DO NOTHING
            """,
            (
                file_id,
                version,
                f"<block:{file_id}/{version}>",
                json.dumps([block_id]),
                json.dumps({block_id: expected_digest} if expected_digest else {}),
                now,
            ),
        )
        self.db.execute(
            """
            INSERT INTO sb_blocks
                (file_id, version, block_id, expected_digest, received_digest,
                 status, attempts, last_error, last_receipt_id, updated_at)
            VALUES (?, ?, ?, ?, NULL, 'pending', 0, NULL, NULL, ?)
            ON CONFLICT(file_id, version, block_id) DO UPDATE SET
                expected_digest = COALESCE(sb_blocks.expected_digest, excluded.expected_digest)
            """,
            (file_id, version, block_id, expected_digest, now),
        )
        version_row = self.get_version(file_id, version)
        if version_row is not None:
            order = json.loads(version_row["block_order"])
            if block_id not in order:
                order.append(block_id)
                self.db.execute(
                    "UPDATE sb_versions SET block_order = ? WHERE file_id = ? AND version = ?",
                    (json.dumps(order, ensure_ascii=False), file_id, version),
                )
        self.db.conn.commit()

    def get_file(self, file_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM sb_files WHERE file_id = ?", (file_id,))

    def get_version(self, file_id: str, version: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM sb_versions WHERE file_id = ? AND version = ?",
            (file_id, version),
        )

    def list_versions(self, file_id: str) -> list[dict[str, Any]]:
        return self._dicts(
            "SELECT * FROM sb_versions WHERE file_id = ? ORDER BY created_at, rowid",
            (file_id,),
        )

    def get_block(
        self, file_id: str, version: str, block_id: str
    ) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM sb_blocks WHERE file_id = ? AND version = ? AND block_id = ?",
            (file_id, version, block_id),
        )

    def list_blocks(self, file_id: str, version: str) -> list[dict[str, Any]]:
        version_row = self.get_version(file_id, version)
        order = json.loads(version_row["block_order"]) if version_row else []
        blocks = {
            row["block_id"]: row
            for row in self._dicts(
                "SELECT * FROM sb_blocks WHERE file_id = ? AND version = ?",
                (file_id, version),
            )
        }
        return [blocks[block_id] for block_id in order if block_id in blocks]

    def published_version(self, file_id: str) -> str | None:
        row = self.get_file(file_id)
        return row["published_version"] if row else None

    # -- deliveries / receipts ---------------------------------------------

    def record_delivery(
        self,
        file_id: str,
        version: str,
        block_id: str,
        digest: str | None,
        matches_manifest: bool,
        outcome: str,
        receipt_id: str | None = None,
        error: str | None = None,
    ) -> str:
        delivery_id = new_id("DLV")
        self.db["sb_deliveries"].insert(
            {
                "delivery_id": delivery_id,
                "file_id": file_id,
                "version": version,
                "block_id": block_id,
                "digest": digest,
                "matches_manifest": 1 if matches_manifest else 0,
                "outcome": outcome,
                "receipt_id": receipt_id,
                "error": error,
                "created_at": utcnow(),
            }
        )
        return delivery_id

    def receipt_for_coordinate(
        self, file_id: str, version: str, block_id: str, digest: str
    ) -> dict[str, Any] | None:
        return self._one(
            """
            SELECT * FROM sb_receipts
            WHERE file_id = ? AND version = ? AND block_id = ? AND digest = ?
            """,
            (file_id, version, block_id, digest),
        )

    def receipt_by_id(self, receipt_id: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM sb_receipts WHERE receipt_id = ?", (receipt_id,)
        )

    def find_source_processed_receipt(
        self, file_id: str, digest: str, coordinate: tuple[str, str]
    ) -> dict[str, Any] | None:
        current_version, current_block = coordinate
        return self._one(
            """
            SELECT * FROM sb_receipts
            WHERE file_id = ? AND digest = ? AND action = 'processed'
              AND NOT (version = ? AND block_id = ?)
            ORDER BY created_at ASC, receipt_id ASC
            LIMIT 1
            """,
            (file_id, digest, current_version, current_block),
        )

    def list_receipts(
        self, file_id: str | None = None, version: str | None = None
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM sb_receipts WHERE 1 = 1"
        params: list[Any] = []
        if file_id is not None:
            sql += " AND file_id = ?"
            params.append(file_id)
        if version is not None:
            sql += " AND version = ?"
            params.append(version)
        sql += " ORDER BY created_at, rowid"
        return self._dicts(sql, tuple(params))

    def receipt_landing_rows(self, receipt_id: str) -> list[dict[str, Any]]:
        return self._dicts(
            "SELECT * FROM sb_item_landing WHERE receipt_id = ? ORDER BY item_key",
            (receipt_id,),
        )

    def reuse_entries(self, file_id: str) -> list[dict[str, Any]]:
        return self._dicts(
            """
            SELECT r.*, s.version AS source_version, s.block_id AS source_block_id,
                   s.receipt_id AS source_receipt_pk
            FROM sb_receipts r
            LEFT JOIN sb_receipts s ON r.source_receipt_id = s.receipt_id
            WHERE r.file_id = ? AND r.action = 'reused'
            ORDER BY r.created_at, r.rowid
            """,
            (file_id,),
        )

    def deliveries(self, file_id: str | None = None) -> list[dict[str, Any]]:
        if file_id is None:
            return self._dicts("SELECT * FROM sb_deliveries ORDER BY created_at, rowid")
        return self._dicts(
            "SELECT * FROM sb_deliveries WHERE file_id = ? ORDER BY created_at, rowid",
            (file_id,),
        )

    def pending_records(
        self, file_id: str | None = None, version: str | None = None
    ) -> list[dict]:
        sql = "SELECT * FROM sb_pending_records WHERE 1 = 1"
        params: list[Any] = []
        if file_id is not None:
            sql += " AND file_id = ?"
            params.append(file_id)
        if version is not None:
            sql += " AND version = ?"
            params.append(version)
        sql += " ORDER BY created_at, rowid"
        return self._dicts(sql, tuple(params))

    def recovery_events(self, run_id: str | None = None) -> list[dict[str, Any]]:
        if run_id is None:
            return self._dicts(
                "SELECT * FROM sb_recovery_events ORDER BY created_at, rowid"
            )
        return self._dicts(
            "SELECT * FROM sb_recovery_events WHERE run_id = ? ORDER BY created_at, rowid",
            (run_id,),
        )

    def publish_events(self, file_id: str) -> list[dict[str, Any]]:
        return self._dicts(
            "SELECT * FROM sb_publish_events WHERE file_id = ? ORDER BY created_at, rowid",
            (file_id,),
        )

    def publish_changes(self, event_id: str) -> list[dict[str, Any]]:
        return self._dicts(
            "SELECT * FROM sb_publish_changes WHERE event_id = ? ORDER BY item_key",
            (event_id,),
        )

    # -- atomic confirmation of business rows + receipt --------------------

    def commit_confirmation(
        self,
        *,
        file_id: str,
        version: str,
        block_id: str,
        digest: str,
        action: str,
        receipt_id: str,
        row_keys: list[str],
        landing_rows: list[dict[str, Any]],
        source_receipt_id: str | None,
        note: str | None,
        delivery_outcome: str,
        matches_manifest: bool,
    ) -> str:
        """Commit business landing rows and the processing receipt atomically.

        Returns the delivery id. The caller invokes any crash/ack hook only
        after this method returns, i.e. after the commit is durable.
        """
        now = utcnow()
        delivery_id = new_id("DLV")
        with self.db.atomic():
            self.db["sb_receipts"].insert(
                {
                    "receipt_id": receipt_id,
                    "file_id": file_id,
                    "version": version,
                    "block_id": block_id,
                    "digest": digest,
                    "action": action,
                    "source_receipt_id": source_receipt_id,
                    "row_count": len(row_keys),
                    "row_keys_json": json.dumps(row_keys, ensure_ascii=False),
                    "note": note,
                    "created_at": now,
                }
            )
            if landing_rows:
                self.db["sb_item_landing"].insert_all(landing_rows)
            self.db.execute(
                """
                UPDATE sb_blocks
                   SET received_digest = ?, status = 'confirmed', attempts = attempts + 1,
                       last_error = NULL, last_receipt_id = ?, updated_at = ?
                 WHERE file_id = ? AND version = ? AND block_id = ?
                """,
                (digest, receipt_id, now, file_id, version, block_id),
            )
            self.db["sb_deliveries"].insert(
                {
                    "delivery_id": delivery_id,
                    "file_id": file_id,
                    "version": version,
                    "block_id": block_id,
                    "digest": digest,
                    "matches_manifest": 1 if matches_manifest else 0,
                    "outcome": delivery_outcome,
                    "receipt_id": receipt_id,
                    "error": None,
                    "created_at": now,
                }
            )
        return delivery_id

    def record_failure(
        self,
        *,
        file_id: str,
        version: str,
        block_id: str,
        digest: str | None,
        original_payload: Any,
        error: str,
        bad_field: str | None = None,
        bad_value: object = None,
        outcome: str = "conversion_failed",
    ) -> str:
        """Persist a failed block as a redoable pending record with original values."""
        now = utcnow()
        pending_id = (
            f"PEND-{file_id}-{version}-{block_id}-{(digest or 'nodigest')[:12]}"
        )
        delivery_id = new_id("DLV")
        with self.db.atomic():
            self.db.execute(
                """
                INSERT INTO sb_pending_records
                    (pending_id, file_id, version, block_id, digest,
                     original_payload_json, bad_field, bad_value, error,
                     status, created_at, resolved_at, resolved_receipt_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, NULL, NULL)
                ON CONFLICT(file_id, version, block_id, digest) DO UPDATE SET
                    original_payload_json = excluded.original_payload_json,
                    bad_field = excluded.bad_field,
                    bad_value = excluded.bad_value,
                    error = excluded.error,
                    status = 'pending',
                    resolved_at = NULL,
                    resolved_receipt_id = NULL
                """,
                (
                    pending_id,
                    file_id,
                    version,
                    block_id,
                    digest,
                    canonical_json(original_payload),
                    bad_field,
                    None if bad_value is None else str(bad_value),
                    error,
                    now,
                ),
            )
            self.db.execute(
                """
                UPDATE sb_blocks
                   SET received_digest = COALESCE(?, received_digest), status = 'failed',
                       attempts = attempts + 1, last_error = ?, updated_at = ?
                 WHERE file_id = ? AND version = ? AND block_id = ?
                """,
                (digest, error, now, file_id, version, block_id),
            )
            self.db["sb_deliveries"].insert(
                {
                    "delivery_id": delivery_id,
                    "file_id": file_id,
                    "version": version,
                    "block_id": block_id,
                    "digest": digest,
                    "matches_manifest": 1,
                    "outcome": outcome,
                    "receipt_id": None,
                    "error": error,
                    "created_at": now,
                }
            )
        return pending_id

    def record_mismatch(
        self,
        *,
        file_id: str,
        version: str,
        block_id: str,
        expected_digest: str | None,
        actual_digest: str,
        error: str,
    ) -> str:
        now = utcnow()
        delivery_id = new_id("DLV")
        with self.db.atomic():
            self.db.execute(
                """
                UPDATE sb_blocks
                   SET received_digest = ?, status = 'mismatch', attempts = attempts + 1,
                       last_error = ?, updated_at = ?
                 WHERE file_id = ? AND version = ? AND block_id = ?
                """,
                (actual_digest, error, now, file_id, version, block_id),
            )
            self.db["sb_deliveries"].insert(
                {
                    "delivery_id": delivery_id,
                    "file_id": file_id,
                    "version": version,
                    "block_id": block_id,
                    "digest": actual_digest,
                    "matches_manifest": 0,
                    "outcome": "digest_mismatch",
                    "receipt_id": None,
                    "error": error,
                    "created_at": now,
                }
            )
        return delivery_id

    def record_already_confirmed_delivery(
        self,
        *,
        file_id: str,
        version: str,
        block_id: str,
        digest: str,
        receipt_id: str,
    ) -> str:
        delivery_id = new_id("DLV")
        self.db["sb_deliveries"].insert(
            {
                "delivery_id": delivery_id,
                "file_id": file_id,
                "version": version,
                "block_id": block_id,
                "digest": digest,
                "matches_manifest": 1,
                "outcome": "already_confirmed",
                "receipt_id": receipt_id,
                "error": None,
                "created_at": utcnow(),
            }
        )
        return delivery_id

    def add_recovery_event(
        self,
        *,
        run_id: str,
        kind: str,
        file_id: str | None = None,
        version: str | None = None,
        block_id: str | None = None,
        receipt_id: str | None = None,
        detail: str | None = None,
    ) -> str:
        event_id = new_id("RCV")
        self.db["sb_recovery_events"].insert(
            {
                "event_id": event_id,
                "run_id": run_id,
                "file_id": file_id,
                "version": version,
                "block_id": block_id,
                "receipt_id": receipt_id,
                "kind": kind,
                "detail": detail,
                "created_at": utcnow(),
            }
        )
        return event_id

    # -- quorum and version assembly ---------------------------------------

    def quorum_status(
        self, file_id: str, version: str
    ) -> tuple[bool, list[dict[str, Any]]]:
        blocks = self.list_blocks(file_id, version)
        checks: list[dict[str, Any]] = []
        complete = True
        for block in blocks:
            receipt = None
            if block["last_receipt_id"]:
                receipt = self.receipt_by_id(block["last_receipt_id"])
            ok = (
                block["status"] == "confirmed"
                and receipt is not None
                and receipt["digest"] == block["expected_digest"]
            )
            if not ok:
                complete = False
            checks.append(
                {
                    "block_id": block["block_id"],
                    "status": block["status"],
                    "expected_digest": block["expected_digest"],
                    "received_digest": block["received_digest"],
                    "receipt_id": block["last_receipt_id"],
                    "confirmed": ok,
                }
            )
        return complete, checks

    def assemble_version_rows(self, file_id: str, version: str) -> list[dict[str, Any]]:
        """Assemble the effective business rows for a version.

        Processed blocks contribute their landing rows. Reused blocks follow
        ``source_receipt_id`` to the original block's landing rows (the
        digests are identical by construction).
        """
        version_row = self.get_version(file_id, version)
        order = json.loads(version_row["block_order"]) if version_row else []
        blocks = {row["block_id"]: row for row in self.list_blocks(file_id, version)}
        assembled: list[dict[str, Any]] = []
        for block_id in order:
            block = blocks.get(block_id)
            if block is None or not block["last_receipt_id"]:
                continue
            receipt = self.receipt_by_id(block["last_receipt_id"])
            if receipt is None:
                continue
            source_receipt_id = receipt["receipt_id"]
            via_reuse = False
            category = "reprocessed"
            if receipt["action"] == "reused" and receipt["source_receipt_id"]:
                source_receipt_id = receipt["source_receipt_id"]
                via_reuse = True
                category = "carried_reused"
            for landing in self.receipt_landing_rows(source_receipt_id):
                assembled.append(
                    {
                        "item_key": landing["item_key"],
                        "name": landing["name"],
                        "price": landing["price"],
                        "qty": landing["qty"],
                        "block_id": block_id,
                        "receipt_id": receipt["receipt_id"],
                        "source_receipt_id": source_receipt_id,
                        "via_reuse": via_reuse,
                        "category": category,
                        "row_json": landing["row_json"],
                    }
                )
        return assembled

    # -- publish / atomic version switch ------------------------------------

    def promote_version(self, file_id: str, version: str) -> dict[str, Any]:
        complete, checks = self.quorum_status(file_id, version)
        if not complete:
            from .errors import QuorumNotComplete

            missing = [check for check in checks if not check["confirmed"]]
            raise QuorumNotComplete(file_id, version, missing)

        assembled = self.assemble_version_rows(file_id, version)
        event_id = new_id("PUB")
        now = utcnow()
        file_row = self.get_file(file_id)
        from_version = file_row["published_version"] if file_row else None
        previous_rows = {
            row["sku"]: row
            for row in self._dicts(
                "SELECT * FROM supplier_items WHERE pub_file_id = ?", (file_id,)
            )
        }

        live_records: list[dict[str, Any]] = []
        change_rows: list[dict[str, Any]] = []
        for item in assembled:
            key = item["item_key"]
            after_fields = {
                "name": item["name"],
                "price": item["price"],
                "qty": item["qty"],
            }
            before = previous_rows.get(key)
            before_json = None
            change_kind = "insert"
            if before is not None:
                before_fields = {
                    "name": before["name"],
                    "price": before["price"],
                    "qty": before["qty"],
                }
                before_json = canonical_json(before_fields)
                change_kind = "unchanged" if before_fields == after_fields else "update"
            after_json = canonical_json(after_fields)
            live_records.append(
                {
                    "pub_file_id": file_id,
                    "sku": key,
                    "name": item["name"],
                    "price": item["price"],
                    "qty": item["qty"],
                    "pub_version": version,
                    "pub_block_id": item["block_id"],
                    "pub_digest": next(
                        check["expected_digest"]
                        for check in checks
                        if check["block_id"] == item["block_id"]
                    ),
                    "origin_receipt_id": item["receipt_id"],
                    "reused": 1 if item["via_reuse"] else 0,
                    "published_at": now,
                }
            )
            change_rows.append(
                {
                    "event_id": event_id,
                    "file_id": file_id,
                    "from_version": from_version,
                    "to_version": version,
                    "item_key": key,
                    "change_kind": change_kind,
                    "category": item["category"],
                    "receipt_id": item["receipt_id"],
                    "before_json": before_json,
                    "after_json": after_json,
                }
            )

        changes_summary = [
            {
                "item_key": row["item_key"],
                "change_kind": row["change_kind"],
                "category": row["category"],
                "receipt_id": row["receipt_id"],
            }
            for row in change_rows
        ]

        with self.db.atomic():
            if live_records:
                self.db["supplier_items"].upsert_all(
                    live_records, pk=("pub_file_id", "sku")
                )
            self.db["sb_publish_events"].insert(
                {
                    "event_id": event_id,
                    "file_id": file_id,
                    "from_version": from_version,
                    "to_version": version,
                    "changes_json": json.dumps(changes_summary, ensure_ascii=False),
                    "created_at": now,
                }
            )
            self.db["sb_publish_changes"].insert_all(change_rows)
            self.db.execute(
                "UPDATE sb_files SET published_version = ?, updated_at = ? WHERE file_id = ?",
                (version, now, file_id),
            )
            self.db.execute(
                """
                UPDATE sb_versions SET status = 'published', completed_at = COALESCE(completed_at, ?),
                   published_at = ?
                 WHERE file_id = ? AND version = ?
                """,
                (now, now, file_id, version),
            )
        return {
            "event_id": event_id,
            "file_id": file_id,
            "version": version,
            "to_version": version,
            "from_version": from_version,
            "changes": changes_summary,
            "item_count": len(live_records),
        }

    def published_items(self, file_id: str) -> list[dict[str, Any]]:
        return self._dicts(
            "SELECT * FROM supplier_items WHERE pub_file_id = ? ORDER BY sku",
            (file_id,),
        )

    def counts(self) -> dict[str, int]:
        names = [
            "sb_files",
            "sb_versions",
            "sb_blocks",
            "sb_receipts",
            "sb_item_landing",
            "sb_pending_records",
            "sb_deliveries",
            "sb_recovery_events",
            "sb_publish_events",
            "sb_publish_changes",
            "supplier_items",
        ]
        return {
            name: self._one(f"SELECT COUNT(*) AS c FROM {name}")["c"]  # type: ignore[index]
            for name in names
        }

    def backup_database(self, target: str | Path) -> Path:
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        backup = Database(str(target))
        self.db.conn.backup(backup.conn)
        backup.close()
        return target
