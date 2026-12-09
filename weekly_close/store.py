"""Persistent ledger store for supplier weekly report ingestion.

The store is the system of record for accepted batches, immutable editions,
effective records and the published pointer per ``(supplier, service_day)``.

Properties that the business rules require are enforced here:

* batch fingerprints are unique, so re-uploading the same bytes never creates
  a second batch, edition or transaction;
* a batch's edition/records/pointers/events are committed in one SQLite
  transaction (a simulated interruption rolls the whole batch back, leaving the
  previous complete published edition visible);
* edition snapshots and published views are written via temp-file +
  ``os.replace`` so readers never observe a half-written view.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .model import jsonable


class SimulatedInterruption(RuntimeError):
    """Raised by fault injection to exercise atomic publish recovery."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def slugify(value: str) -> str:
    keep = []
    for char in str(value):
        if char.isalnum() or ord(char) > 127:
            keep.append(char)
        elif char in "-_":
            keep.append(char)
        else:
            keep.append("_")
    text = "".join(keep).strip("_")
    return text or "scope"


def atomic_write_json(path: Path, payload: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(jsonable(payload), handle, ensure_ascii=False, indent=2, sort_keys=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    fingerprint   TEXT PRIMARY KEY,
    batch_id       TEXT,
    file_name      TEXT,
    source_path    TEXT,
    supplier       TEXT,
    report_kind    TEXT,
    edition_label  TEXT,
    status         TEXT NOT NULL,
    outcome_json   TEXT NOT NULL,
    audit_json     TEXT,
    received_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS batch_id_owners (
    batch_id    TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS editions (
    edition_uid        TEXT PRIMARY KEY,
    supplier           TEXT NOT NULL,
    service_day        TEXT NOT NULL,
    seq                INTEGER NOT NULL,
    edition_label      TEXT,
    kind               TEXT NOT NULL,
    parent_uid         TEXT,
    batch_fingerprint  TEXT NOT NULL,
    record_count       INTEGER NOT NULL,
    snapshot_path      TEXT,
    created_at         TEXT NOT NULL,
    UNIQUE (supplier, service_day, seq)
);
CREATE TABLE IF NOT EXISTS edition_records (
    supplier      TEXT NOT NULL,
    service_day   TEXT NOT NULL,
    record_id     TEXT NOT NULL,
    edition_uid   TEXT NOT NULL,
    fields_json   TEXT NOT NULL,
    source_file   TEXT,
    source_sheet  TEXT,
    source_row    INTEGER,
    id_coord      TEXT,
    segment_index INTEGER,
    PRIMARY KEY (supplier, service_day, record_id, edition_uid)
);
CREATE TABLE IF NOT EXISTS pointers (
    supplier            TEXT NOT NULL,
    service_day         TEXT NOT NULL,
    current_edition_uid TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    PRIMARY KEY (supplier, service_day)
);
CREATE TABLE IF NOT EXISTS events (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    at         TEXT NOT NULL,
    fingerprint TEXT,
    type       TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
"""


class LedgerStore:
    def __init__(self, state_dir: str | Path):
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.versions_dir = self.state_dir / "versions"
        self.published_dir = self.state_dir / "published"
        self.versions_dir.mkdir(exist_ok=True)
        self.published_dir.mkdir(exist_ok=True)
        self.db_path = self.state_dir / "ledger.db"
        self.conn = sqlite3.connect(str(self.db_path), isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def transaction(self, fault: str | None = None) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
            if fault == "before_commit":
                raise SimulatedInterruption("fault injection: interrupt before batch commit")
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    # ------------------------------------------------------------------ batches
    def get_batch(self, fingerprint: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM batches WHERE fingerprint=?", (fingerprint,)
        ).fetchone()
        return dict(row) if row else None

    def get_batch_id_owner(self, batch_id: str) -> str | None:
        row = self.conn.execute(
            "SELECT fingerprint FROM batch_id_owners WHERE batch_id=?", (batch_id,)
        ).fetchone()
        return row["fingerprint"] if row else None

    def list_batches(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM batches ORDER BY rowid").fetchall()
        return [dict(row) for row in rows]

    def record_rejected_batch(
        self,
        report,
        outcome: dict[str, Any],
        audit: dict[str, Any],
    ) -> None:
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """INSERT INTO batches
                   (fingerprint, batch_id, file_name, source_path, supplier, report_kind,
                    edition_label, status, outcome_json, audit_json, received_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(fingerprint) DO UPDATE SET
                     status=excluded.status, outcome_json=excluded.outcome_json,
                     audit_json=excluded.audit_json, received_at=excluded.received_at""",
                (
                    report.sha256, report.batch_id, report.file_name, report.path,
                    report.supplier, report.report_kind, report.edition, "rejected",
                    json.dumps(jsonable(outcome), ensure_ascii=False),
                    json.dumps(jsonable(audit), ensure_ascii=False), now,
                ),
            )
            if report.batch_id:
                conn.execute(
                    "INSERT OR IGNORE INTO batch_id_owners(batch_id, fingerprint) VALUES (?,?)",
                    (report.batch_id, report.sha256),
                )
            conn.execute(
                "INSERT INTO events(at, fingerprint, type, payload_json) VALUES (?,?,?,?)",
                (now, report.sha256, "batch_rejected",
                 json.dumps({"file": report.file_name, "reasons": outcome.get("reasons", [])},
                            ensure_ascii=False)),
            )

    # ----------------------------------------------------------------- editions
    def current_pointer(self, supplier: str, service_day: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM pointers WHERE supplier=? AND service_day=?",
            (supplier, service_day),
        ).fetchone()
        return dict(row) if row else None

    def current_edition(self, supplier: str, service_day: str) -> dict[str, Any] | None:
        pointer = self.current_pointer(supplier, service_day)
        if not pointer:
            return None
        row = self.conn.execute(
            "SELECT * FROM editions WHERE edition_uid=?", (pointer["current_edition_uid"],)
        ).fetchone()
        return dict(row) if row else None

    def current_records(self, supplier: str, service_day: str) -> list[dict[str, Any]]:
        edition = self.current_edition(supplier, service_day)
        if not edition:
            return []
        rows = self.conn.execute(
            "SELECT * FROM edition_records WHERE edition_uid=? ORDER BY rowid",
            (edition["edition_uid"],),
        ).fetchall()
        records = []
        for row in rows:
            item = dict(row)
            item["fields"] = json.loads(item.pop("fields_json"))
            records.append(item)
        return records

    def next_seq(self, conn: sqlite3.Connection, supplier: str, service_day: str) -> int:
        row = conn.execute(
            "SELECT COALESCE(MAX(seq),0)+1 AS next_seq FROM editions WHERE supplier=? AND service_day=?",
            (supplier, service_day),
        ).fetchone()
        return int(row["next_seq"])

    def apply_scope(
        self,
        conn: sqlite3.Connection,
        *,
        report,
        scope: dict[str, Any],
        fault: str | None = None,
    ) -> dict[str, Any]:
        """Persist one ``(supplier, service_day)`` edition inside the batch tx."""
        supplier = scope["supplier"]
        service_day = scope["service_day"]
        seq = self.next_seq(conn, supplier, service_day)
        edition_uid = f"E-{slugify(supplier)}-{service_day}-{seq}"
        now = utc_now_iso()
        records = scope["new_records"]
        snapshot = {
            "edition_uid": edition_uid,
            "supplier": supplier,
            "service_day": service_day,
            "seq": seq,
            "edition_label": scope.get("edition_label"),
            "kind": scope["mode"],
            "batch_fingerprint": report.sha256,
            "parent_uid": scope.get("parent_uid"),
            "created_at": now,
            "records": records,
        }
        snapshot_path = self.versions_dir / f"{edition_uid}.json"
        atomic_write_json(snapshot_path, snapshot)

        conn.execute(
            """INSERT INTO editions
               (edition_uid, supplier, service_day, seq, edition_label, kind, parent_uid,
                batch_fingerprint, record_count, snapshot_path, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                edition_uid, supplier, service_day, seq, scope.get("edition_label"),
                scope["mode"], scope.get("parent_uid"), report.sha256, len(records),
                str(snapshot_path), now,
            ),
        )
        for record in records:
            conn.execute(
                """INSERT INTO edition_records
                   (supplier, service_day, record_id, edition_uid, fields_json,
                    source_file, source_sheet, source_row, id_coord, segment_index)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    supplier, service_day, record["record_id"], edition_uid,
                    json.dumps(record.get("fields", {}), ensure_ascii=False),
                    record.get("source_file"), record.get("source_sheet"),
                    record.get("source_row"), record.get("id_coord"),
                    record.get("segment_index"),
                ),
            )
        conn.execute(
            """INSERT INTO pointers(supplier, service_day, current_edition_uid, updated_at)
               VALUES (?,?,?,?)
               ON CONFLICT(supplier, service_day) DO UPDATE SET
                 current_edition_uid=excluded.current_edition_uid, updated_at=excluded.updated_at""",
            (supplier, service_day, edition_uid, now),
        )
        conn.execute(
            "INSERT INTO events(at, fingerprint, type, payload_json) VALUES (?,?,?,?)",
            (now, report.sha256, "scope_published",
             json.dumps({"supplier": supplier, "service_day": service_day,
                         "edition_uid": edition_uid, "seq": seq,
                         "mode": scope["mode"], "records": len(records),
                         "additions": scope.get("addition_ids", []),
                         "corrections": scope.get("correction_ids", []),
                         "cancellations": scope.get("cancellation_ids", [])},
                        ensure_ascii=False)),
        )
        scope["edition_uid"] = edition_uid
        scope["seq"] = seq
        scope["published_at"] = now
        return snapshot

    def commit_accepted_batch(
        self,
        report,
        outcome: dict[str, Any],
        scopes: list[dict[str, Any]],
        audit: dict[str, Any],
        fault: str | None = None,
    ) -> None:
        now = utc_now_iso()
        with self.transaction(fault=fault) as conn:
            # Apply scopes first so plan dicts carry assigned edition UIDs/seq
            # before the outcome snapshot is serialised into the batch row.
            for scope in scopes:
                self.apply_scope(conn, report=report, scope=scope, fault=None)
            conn.execute(
                """INSERT INTO batches
                   (fingerprint, batch_id, file_name, source_path, supplier, report_kind,
                    edition_label, status, outcome_json, audit_json, received_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    report.sha256, report.batch_id, report.file_name, report.path,
                    report.supplier, report.report_kind, report.edition, "accepted",
                    json.dumps(jsonable(outcome), ensure_ascii=False),
                    json.dumps(jsonable(audit), ensure_ascii=False), now,
                ),
            )
            if report.batch_id:
                conn.execute(
                    "INSERT OR IGNORE INTO batch_id_owners(batch_id, fingerprint) VALUES (?,?)",
                    (report.batch_id, report.sha256),
                )
            conn.execute(
                "INSERT INTO events(at, fingerprint, type, payload_json) VALUES (?,?,?,?)",
                (now, report.sha256, "batch_accepted",
                 json.dumps({"file": report.file_name,
                             "scopes": [f"{s['supplier']}/{s['service_day']}" for s in scopes]},
                            ensure_ascii=False)),
            )
        self.publish_all_views()

    def publish_all_views(self) -> list[Path]:
        """Atomically refresh every published view file from the committed pointers."""
        paths: list[Path] = []
        rows = self.conn.execute("SELECT * FROM pointers ORDER BY supplier, service_day").fetchall()
        for pointer in rows:
            edition = self.current_edition(pointer["supplier"], pointer["service_day"])
            records = self.current_records(pointer["supplier"], pointer["service_day"])
            view = {
                "supplier": pointer["supplier"],
                "service_day": pointer["service_day"],
                "current_edition_uid": pointer["current_edition_uid"],
                "seq": edition["seq"] if edition else None,
                "edition_label": edition["edition_label"] if edition else None,
                "kind": edition["kind"] if edition else None,
                "batch_fingerprint": edition["batch_fingerprint"] if edition else None,
                "updated_at": pointer["updated_at"],
                "record_count": len(records),
                "records": records,
            }
            path = self.published_dir / f"{slugify(pointer['supplier'])}__{pointer['service_day']}.json"
            atomic_write_json(path, view)
            paths.append(path)
        return paths

    def published_view(self, supplier: str, service_day: str) -> dict[str, Any] | None:
        path = self.published_dir / f"{slugify(supplier)}__{service_day}.json"
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        pointer = self.current_pointer(supplier, service_day)
        if not pointer:
            return None
        records = self.current_records(supplier, service_day)
        edition = self.current_edition(supplier, service_day)
        return {
            "supplier": supplier,
            "service_day": service_day,
            "current_edition_uid": pointer["current_edition_uid"],
            "seq": edition["seq"] if edition else None,
            "edition_label": edition["edition_label"] if edition else None,
            "record_count": len(records),
            "records": records,
        }

    def event_log(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM events ORDER BY seq").fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item.pop("payload_json"))
            result.append(item)
        return result
