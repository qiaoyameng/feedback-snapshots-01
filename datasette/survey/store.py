"""SQLite persistence for survey batches and immutable issued releases.

Input tables (batches, frame rows, ballots) are the append-friendly working
records delivered by archives and supplements.  Every call to
:meth:`SurveyStore.insert_release` writes a complete, immutable snapshot:

* ``survey_releases.summary_json`` holds the full computed report,
* ``survey_release_persons`` holds one frozen row per person in the release,
* ``survey_release_conflicts`` holds the per-conflict explanations.

Release rows are never updated or deleted, so pagination, region summaries and
exports that pin a ``release_id`` always read the same issuance even after a
new supplement creates a newer release.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .engine import Ballot, FrameRow

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS survey_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS survey_batches (
    batch_id TEXT PRIMARY KEY,
    period_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('archive', 'supplement')),
    seq INTEGER NOT NULL,
    label TEXT,
    received_at TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS survey_frame (
    batch_id TEXT NOT NULL REFERENCES survey_batches(batch_id),
    person_id TEXT NOT NULL,
    region_id TEXT NOT NULL,
    weight REAL NOT NULL DEFAULT 0,
    ordinal INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (batch_id, person_id)
);
CREATE TABLE IF NOT EXISTS survey_ballots (
    ballot_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES survey_batches(batch_id),
    person_id TEXT NOT NULL,
    region_id TEXT NOT NULL,
    value REAL NOT NULL,
    is_correction INTEGER NOT NULL DEFAULT 0,
    ordinal INTEGER NOT NULL DEFAULT 0,
    label TEXT,
    note TEXT
);
CREATE INDEX IF NOT EXISTS idx_survey_frame_person ON survey_frame(person_id);
CREATE INDEX IF NOT EXISTS idx_survey_frame_region ON survey_frame(region_id);
CREATE INDEX IF NOT EXISTS idx_survey_ballots_person ON survey_ballots(person_id);
CREATE INDEX IF NOT EXISTS idx_survey_ballots_region ON survey_ballots(region_id);
CREATE INDEX IF NOT EXISTS idx_survey_ballots_batch ON survey_ballots(batch_id);

CREATE TABLE IF NOT EXISTS survey_releases (
    release_id TEXT PRIMARY KEY,
    period_id TEXT NOT NULL,
    version_no INTEGER NOT NULL,
    label TEXT,
    issued_at TEXT NOT NULL,
    input_fingerprint TEXT NOT NULL,
    idempotency_key TEXT UNIQUE,
    region_count INTEGER NOT NULL DEFAULT 0,
    person_count INTEGER NOT NULL DEFAULT 0,
    conflict_count INTEGER NOT NULL DEFAULT 0,
    summary_json TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_survey_releases_period_version
    ON survey_releases(period_id, version_no);

CREATE TABLE IF NOT EXISTS survey_release_persons (
    release_id TEXT NOT NULL REFERENCES survey_releases(release_id),
    person_id TEXT NOT NULL,
    region_id TEXT NOT NULL,
    frame_region_id TEXT,
    status TEXT NOT NULL,
    value REAL,
    weight REAL NOT NULL DEFAULT 0,
    adopted_ballot_id TEXT,
    conflict_key TEXT,
    ordinal INTEGER NOT NULL DEFAULT 0,
    detail_json TEXT,
    PRIMARY KEY (release_id, person_id)
);
CREATE INDEX IF NOT EXISTS idx_survey_rp_region
    ON survey_release_persons(release_id, region_id, ordinal, person_id);
CREATE INDEX IF NOT EXISTS idx_survey_rp_status
    ON survey_release_persons(release_id, status);

CREATE TABLE IF NOT EXISTS survey_release_conflicts (
    release_id TEXT NOT NULL REFERENCES survey_releases(release_id),
    conflict_key TEXT NOT NULL,
    person_id TEXT NOT NULL,
    regions_json TEXT NOT NULL,
    explanation_zh TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    PRIMARY KEY (release_id, conflict_key)
);
"""


class SurveyStoreError(RuntimeError):
    """Raised when survey persistence contracts are violated."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def slugify_period(period_id: str) -> str:
    cleaned = "".join(char if char.isalnum() or char in ("-", "_") else "-" for char in period_id)
    return cleaned.strip("-") or "period"


def database_contains_survey_tables(path: str | Path) -> bool:
    """Return True if a SQLite file already contains the survey schema."""
    try:
        connection = sqlite3.connect(f"file:{Path(path)}?mode=ro", uri=True)
    except sqlite3.Error:
        return False
    try:
        row = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='survey_releases'"
        ).fetchone()
        return row is not None
    except sqlite3.Error:
        return False
    finally:
        connection.close()


class SurveyStore:
    """Small SQLite-backed store; one connection per store instance."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(
            self.path, check_same_thread=False, isolation_level=None
        )
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA journal_mode=WAL" if self.path != ":memory:" else "PRAGMA journal_mode=MEMORY")
        self._connection.execute("PRAGMA foreign_keys=ON")
        self.init_schema()

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def init_schema(self) -> None:
        with self._lock:
            self._connection.executescript(SCHEMA_SQL)

    # --------------------------------------------------------------------- meta

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._connection.execute(
                "INSERT INTO survey_meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT value FROM survey_meta WHERE key=?", (key,)
            ).fetchone()
        return row["value"] if row else default

    def set_region_labels(self, period_id: str, labels: dict[str, str]) -> None:
        self.set_meta(f"region_labels:{period_id}", json.dumps(labels, ensure_ascii=False, sort_keys=True))

    def get_region_labels(self, period_id: str) -> dict[str, str]:
        raw = self.get_meta(f"region_labels:{period_id}")
        if not raw:
            return {}
        try:
            labels = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return labels if isinstance(labels, dict) else {}

    # ------------------------------------------------------------------ inputs

    def put_batch(
        self,
        batch_id: str,
        *,
        period_id: str,
        kind: str,
        seq: int,
        label: str | None = None,
        received_at: str | None = None,
        frame: Iterable[FrameRow] = (),
        ballots: Iterable[Ballot] = (),
    ) -> None:
        if kind not in ("archive", "supplement"):
            raise SurveyStoreError(f"unknown batch kind: {kind!r}")
        frame_rows = list(frame)
        ballot_rows = list(ballots)
        with self._lock:
            existing = self._connection.execute(
                "SELECT period_id, kind, seq, label FROM survey_batches WHERE batch_id=?",
                (batch_id,),
            ).fetchone()
            if existing is not None:
                same = (
                    existing["period_id"] == period_id
                    and existing["kind"] == kind
                    and existing["seq"] == seq
                    and (existing["label"] or None) == (label or None)
                )
                if not same:
                    raise SurveyStoreError(
                        f"batch {batch_id!r} already exists with different metadata"
                    )
                self._connection.execute(
                    "DELETE FROM survey_frame WHERE batch_id=?", (batch_id,)
                )
                self._connection.execute(
                    "DELETE FROM survey_ballots WHERE batch_id=?", (batch_id,)
                )
            self._connection.execute(
                """
                INSERT INTO survey_batches
                    (batch_id, period_id, kind, seq, label, received_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(batch_id) DO UPDATE SET
                    period_id=excluded.period_id, kind=excluded.kind, seq=excluded.seq,
                    label=excluded.label, received_at=excluded.received_at
                """,
                (batch_id, period_id, kind, int(seq), label, received_at, utc_now_iso()),
            )
            self._connection.executemany(
                """
                INSERT INTO survey_frame (batch_id, person_id, region_id, weight, ordinal)
                VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (row.batch_id or batch_id, row.person_id, row.region_id, float(row.weight), row.ordinal)
                    for row in frame_rows
                ],
            )
            self._connection.executemany(
                """
                INSERT INTO survey_ballots
                    (ballot_id, batch_id, person_id, region_id, value,
                     is_correction, ordinal, label, note)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        ballot.ballot_id,
                        ballot.batch_id or batch_id,
                        ballot.person_id,
                        ballot.region_id,
                        float(ballot.value),
                        1 if ballot.is_correction else 0,
                        ballot.ordinal,
                        ballot.label or label,
                        ballot.note,
                    )
                    for ballot in ballot_rows
                ],
            )

    def list_batches(self, period_id: str) -> list[sqlite3.Row]:
        with self._lock:
            return list(
                self._connection.execute(
                    """
                    SELECT * FROM survey_batches
                    WHERE period_id=? ORDER BY seq ASC, batch_id ASC
                    """,
                    (period_id,),
                ).fetchall()
            )

    def load_frame(self, period_id: str | None = None) -> list[FrameRow]:
        sql = """
            SELECT f.person_id, f.region_id, f.weight, f.batch_id,
                   b.seq AS batch_seq, f.ordinal
            FROM survey_frame f
            JOIN survey_batches b ON b.batch_id = f.batch_id
        """
        params: tuple[Any, ...] = ()
        if period_id is not None:
            sql += " WHERE b.period_id=?"
            params = (period_id,)
        sql += " ORDER BY b.seq ASC, f.batch_id ASC, f.ordinal ASC, f.person_id ASC"
        with self._lock:
            rows = self._connection.execute(sql, params).fetchall()
        return [
            FrameRow(
                person_id=row["person_id"],
                region_id=row["region_id"],
                weight=row["weight"],
                batch_id=row["batch_id"],
                batch_seq=row["batch_seq"],
                ordinal=row["ordinal"],
            )
            for row in rows
        ]

    def load_ballots(self, period_id: str | None = None) -> list[Ballot]:
        sql = """
            SELECT bl.ballot_id, bl.person_id, bl.region_id, bl.value,
                   bl.batch_id, b.seq AS batch_seq, bl.ordinal,
                   bl.is_correction, bl.label, bl.note
            FROM survey_ballots bl
            JOIN survey_batches b ON b.batch_id = bl.batch_id
        """
        params: tuple[Any, ...] = ()
        if period_id is not None:
            sql += " WHERE b.period_id=?"
            params = (period_id,)
        sql += " ORDER BY b.seq ASC, bl.ordinal ASC, bl.ballot_id ASC"
        with self._lock:
            rows = self._connection.execute(sql, params).fetchall()
        return [
            Ballot(
                ballot_id=row["ballot_id"],
                person_id=row["person_id"],
                region_id=row["region_id"],
                value=row["value"],
                batch_id=row["batch_id"],
                batch_seq=row["batch_seq"],
                ordinal=row["ordinal"],
                is_correction=bool(row["is_correction"]),
                label=row["label"],
                note=row["note"],
            )
            for row in rows
        ]

    def input_fingerprint(self, period_id: str) -> str:
        batches = self.list_batches(period_id)
        if not batches:
            return "empty"
        parts = []
        for batch in batches:
            frame_count = self._connection.execute(
                "SELECT COUNT(*) AS n FROM survey_frame WHERE batch_id=?", (batch["batch_id"],)
            ).fetchone()["n"]
            ballot_count = self._connection.execute(
                "SELECT COUNT(*) AS n FROM survey_ballots WHERE batch_id=?", (batch["batch_id"],)
            ).fetchone()["n"]
            parts.append(
                f"{batch['batch_id']}:{batch['seq']}:{frame_count}:{ballot_count}"
            )
        return "|".join(parts)

    # ----------------------------------------------------------------- releases

    def next_version_no(self, period_id: str) -> int:
        with self._lock:
            row = self._connection.execute(
                "SELECT COALESCE(MAX(version_no), 0) AS n FROM survey_releases WHERE period_id=?",
                (period_id,),
            ).fetchone()
        return int(row["n"]) + 1

    def find_release_by_idempotency_key(self, key: str) -> sqlite3.Row | None:
        with self._lock:
            return self._connection.execute(
                "SELECT * FROM survey_releases WHERE idempotency_key=?", (key,)
            ).fetchone()

    def insert_release(
        self,
        *,
        release_id: str,
        period_id: str,
        version_no: int,
        label: str | None,
        issued_at: str,
        fingerprint: str,
        summary: dict[str, Any],
        person_rows: list[dict[str, Any]],
        conflicts: list[dict[str, Any]],
        idempotency_key: str | None = None,
    ) -> None:
        with self._lock:
            try:
                self._connection.execute("BEGIN IMMEDIATE")
                self._connection.execute(
                    """
                    INSERT INTO survey_releases
                        (release_id, period_id, version_no, label, issued_at,
                         input_fingerprint, idempotency_key, region_count,
                         person_count, conflict_count, summary_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        release_id,
                        period_id,
                        version_no,
                        label,
                        issued_at,
                        fingerprint,
                        idempotency_key,
                        int(summary["totals"]["region_count"]),
                        len(person_rows),
                        int(summary["totals"]["conflict_person_count"]),
                        json.dumps(summary, ensure_ascii=False, sort_keys=True),
                    ),
                )
                self._connection.executemany(
                    """
                    INSERT INTO survey_release_persons
                        (release_id, person_id, region_id, frame_region_id, status,
                         value, weight, adopted_ballot_id, conflict_key, ordinal, detail_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            release_id,
                            row["person_id"],
                            row["region_id"],
                            row.get("frame_region_id"),
                            row["status"],
                            row.get("value"),
                            float(row.get("weight") or 0.0),
                            row.get("adopted_ballot_id"),
                            row.get("conflict_key"),
                            row.get("ordinal", 0),
                            json.dumps(row.get("detail") or {}, ensure_ascii=False, sort_keys=True),
                        )
                        for row in person_rows
                    ],
                )
                self._connection.executemany(
                    """
                    INSERT INTO survey_release_conflicts
                        (release_id, conflict_key, person_id, regions_json,
                         explanation_zh, evidence_json)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            release_id,
                            conflict["conflict_key"],
                            conflict["person_id"],
                            json.dumps(conflict["regions"], ensure_ascii=False),
                            conflict["explanation_zh"],
                            json.dumps(conflict["ballots"], ensure_ascii=False, sort_keys=True),
                        )
                        for conflict in conflicts
                    ],
                )
                self._connection.execute("COMMIT")
            except Exception:
                self._connection.execute("ROLLBACK")
                raise

    def list_releases(self, period_id: str | None = None) -> list[dict[str, Any]]:
        sql = """
            SELECT release_id, period_id, version_no, label, issued_at,
                   input_fingerprint, region_count, person_count, conflict_count
            FROM survey_releases
        """
        params: tuple[Any, ...] = ()
        if period_id is not None:
            sql += " WHERE period_id=?"
            params = (period_id,)
        sql += " ORDER BY period_id ASC, version_no ASC"
        with self._lock:
            rows = self._connection.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def get_release_row(self, release_id: str) -> sqlite3.Row | None:
        with self._lock:
            return self._connection.execute(
                "SELECT * FROM survey_releases WHERE release_id=?", (release_id,)
            ).fetchone()

    def get_release_by_version(self, period_id: str, version_no: int) -> sqlite3.Row | None:
        with self._lock:
            return self._connection.execute(
                "SELECT * FROM survey_releases WHERE period_id=? AND version_no=?",
                (period_id, int(version_no)),
            ).fetchone()

    def latest_release(self, period_id: str) -> sqlite3.Row | None:
        with self._lock:
            return self._connection.execute(
                "SELECT * FROM survey_releases WHERE period_id=? ORDER BY version_no DESC LIMIT 1",
                (period_id,),
            ).fetchone()

    def resolve_release_identifier(self, identifier: str, period_id: str = "current") -> sqlite3.Row | None:
        if identifier == "latest":
            return self.latest_release(period_id)
        row = self.get_release_row(identifier)
        if row is not None:
            return row
        if identifier.startswith("v") and identifier[1:].isdigit():
            return self.get_release_by_version(period_id, int(identifier[1:]))
        if identifier.isdigit():
            return self.get_release_by_version(period_id, int(identifier))
        return None

    # ------------------------------------------------------------- snapshot reads

    def page_release_persons(
        self,
        release_id: str,
        *,
        region_id: str | None = None,
        page: int = 1,
        page_size: int = 10,
        status: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        page = max(1, int(page))
        page_size = max(1, min(int(page_size), 200))
        where = ["release_id=?"]
        params: list[Any] = [release_id]
        if region_id is not None:
            where.append("region_id=?")
            params.append(region_id)
        if status is not None:
            where.append("status=?")
            params.append(status)
        where_sql = " AND ".join(where)
        with self._lock:
            total = self._connection.execute(
                f"SELECT COUNT(*) AS n FROM survey_release_persons WHERE {where_sql}",
                params,
            ).fetchone()["n"]
            rows = self._connection.execute(
                f"""
                SELECT * FROM survey_release_persons
                WHERE {where_sql}
                ORDER BY ordinal ASC, person_id ASC
                LIMIT ? OFFSET ?
                """,
                [*params, page_size, (page - 1) * page_size],
            ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item["detail"] = json.loads(item.pop("detail_json") or "{}")
            items.append(item)
        return items, int(total)

    def all_release_persons(self, release_id: str, region_id: str | None = None) -> list[dict[str, Any]]:
        where = ["release_id=?"]
        params: list[Any] = [release_id]
        if region_id is not None:
            where.append("region_id=?")
            params.append(region_id)
        where_sql = " AND ".join(where)
        with self._lock:
            rows = self._connection.execute(
                f"""
                SELECT * FROM survey_release_persons
                WHERE {where_sql}
                ORDER BY ordinal ASC, person_id ASC
                """,
                params,
            ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item["detail"] = json.loads(item.pop("detail_json") or "{}")
            items.append(item)
        return items

    def get_release_conflicts(self, release_id: str, region_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT * FROM survey_release_conflicts
                WHERE release_id=? ORDER BY conflict_key ASC
                """,
                (release_id,),
            ).fetchall()
        conflicts = []
        for row in rows:
            conflict = dict(row)
            regions = json.loads(conflict.pop("regions_json"))
            evidence = json.loads(conflict.pop("evidence_json"))
            conflict["regions"] = regions
            conflict["ballots"] = evidence
            if region_id is not None and region_id not in regions:
                continue
            conflicts.append(conflict)
        return conflicts

    def new_release_id(self, period_id: str, version_no: int, explicit: str | None) -> str:
        if explicit:
            if self.get_release_row(explicit) is not None:
                raise SurveyStoreError(f"release_id {explicit!r} already exists")
            return explicit
        return f"{slugify_period(period_id)}-v{version_no}-{uuid.uuid4().hex[:8]}"
