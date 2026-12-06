"""SQLite persistence for the daily report.

Persistence boundaries that make restart convergence possible:

* A fetched commit page is persisted as an immutable ``page_batches`` row
  whose natural key is ``(round, ref, pinned head, page)``.  Writing the
  batch, the de-duplicated commits, their provenance links and the ordered
  observation happens in **one transaction**.
* The scan cursor (``ref_scans.last_success_page``) is advanced in a
  separate transaction *after* the page batch is durable.  If the process
  dies in that window, restart re-fetches the cursor page; the batch write
  is a no-op and no commit or attribution is duplicated.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .identity import RefKey

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS rounds (
    round_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    config_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS project_registry (
    project_key TEXT PRIMARY KEY,
    project_id TEXT,
    project_path TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS refs (
    project_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    first_seen_round TEXT,
    last_seen_round TEXT,
    last_known_head TEXT,
    registry_status TEXT NOT NULL DEFAULT 'active',
    deleted_round TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_key, kind, name)
);

CREATE TABLE IF NOT EXISTS ref_scans (
    round_id TEXT NOT NULL,
    project_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    ref_order INTEGER NOT NULL,
    status TEXT NOT NULL,
    start_head TEXT,
    start_page INTEGER NOT NULL DEFAULT 1,
    pinned_ref TEXT,
    end_head TEXT,
    first_obs_seq INTEGER,
    last_obs_seq INTEGER,
    last_success_page INTEGER NOT NULL DEFAULT 0,
    last_success_sha TEXT,
    missing_pages_json TEXT,
    missing_range TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (round_id, project_key, kind, name)
);

CREATE TABLE IF NOT EXISTS observations (
    obs_id TEXT PRIMARY KEY,
    round_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    obs_type TEXT NOT NULL,
    project_key TEXT NOT NULL,
    kind TEXT,
    ref_name TEXT,
    page INTEGER,
    request_ref TEXT,
    head_sha TEXT,
    http_status INTEGER,
    outcome TEXT NOT NULL,
    attempt INTEGER,
    request_path TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (round_id, seq)
);

CREATE TABLE IF NOT EXISTS page_batches (
    batch_key TEXT PRIMARY KEY,
    round_id TEXT NOT NULL,
    project_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    pinned_sha TEXT NOT NULL,
    page_no INTEGER NOT NULL,
    obs_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    commit_shas_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS commits (
    project_key TEXT NOT NULL,
    sha TEXT NOT NULL,
    short_id TEXT,
    title TEXT,
    author_name TEXT,
    author_email TEXT,
    authored_date TEXT,
    committed_date TEXT,
    message TEXT,
    parent_ids_json TEXT,
    first_seen_round TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_key, sha)
);

CREATE TABLE IF NOT EXISTS commit_provenance (
    project_key TEXT NOT NULL,
    sha TEXT NOT NULL,
    round_id TEXT NOT NULL,
    obs_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    ref_name TEXT NOT NULL,
    page INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_key, sha, obs_id)
);

CREATE TABLE IF NOT EXISTS http_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id TEXT,
    project_key TEXT,
    kind TEXT,
    ref_name TEXT,
    obs_type TEXT,
    page INTEGER,
    attempt INTEGER,
    outcome TEXT,
    http_status INTEGER,
    error TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_prov_round ON commit_provenance(round_id);
CREATE INDEX IF NOT EXISTS idx_obs_round ON observations(round_id, seq);
CREATE INDEX IF NOT EXISTS idx_obs_ref ON observations(round_id, project_key, kind, ref_name);
CREATE INDEX IF NOT EXISTS idx_scans_round ON ref_scans(round_id, ref_order);
CREATE INDEX IF NOT EXISTS idx_refs_project ON refs(project_key);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def new_round_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"daily-{stamp}-{uuid.uuid4().hex[:6]}"


class PageBatchResult:
    """Outcome of an idempotent page persistence call."""

    __slots__ = ("obs_id", "seq", "duplicated", "commit_shas")

    def __init__(
        self, obs_id: str, seq: int, duplicated: bool, commit_shas: list[str]
    ) -> None:
        self.obs_id = obs_id
        self.seq = seq
        self.duplicated = duplicated
        self.commit_shas = commit_shas


class ReportStore:
    """Thin SQLite wrapper used by the collector and the report builder."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        if self.path.parent and not self.path.parent.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "ReportStore":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ rounds

    def create_round(
        self, round_id: str | None = None, config: dict[str, Any] | None = None
    ) -> str:
        rid = round_id or new_round_id()
        now = utc_now_iso()
        self.conn.execute(
            "INSERT OR IGNORE INTO rounds (round_id, created_at, status, config_json) "
            "VALUES (?, ?, 'running', ?)",
            (rid, now, json.dumps(config or {}, ensure_ascii=False, sort_keys=True)),
        )
        self.conn.commit()
        return rid

    def get_round(self, round_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM rounds WHERE round_id=?", (round_id,)
        ).fetchone()
        return dict(row) if row else None

    def get_open_round(self) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM rounds WHERE status='running' "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None

    def finish_round(self, round_id: str, status: str) -> None:
        self.conn.execute(
            "UPDATE rounds SET status=?, finished_at=? WHERE round_id=?",
            (status, utc_now_iso(), round_id),
        )
        self.conn.commit()

    # -------------------------------------------------------------- project/ref

    def upsert_project(
        self, project_key: str, project_id: str | None, project_path: str | None
    ) -> None:
        self.conn.execute(
            "INSERT INTO project_registry (project_key, project_id, project_path, updated_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(project_key) DO UPDATE SET "
            "project_id=COALESCE(excluded.project_id, project_registry.project_id), "
            "project_path=COALESCE(excluded.project_path, project_registry.project_path), "
            "updated_at=excluded.updated_at",
            (project_key, project_id, project_path, utc_now_iso()),
        )
        self.conn.commit()

    def upsert_ref_registry(
        self,
        key: RefKey,
        head_sha: str | None,
        round_id: str,
        *,
        registry_status: str = "active",
    ) -> None:
        now = utc_now_iso()
        self.conn.execute(
            "INSERT INTO refs (project_key, kind, name, first_seen_round, "
            "last_seen_round, last_known_head, registry_status, deleted_round, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?) "
            "ON CONFLICT(project_key, kind, name) DO UPDATE SET "
            "last_seen_round=excluded.last_seen_round, "
            "last_known_head=COALESCE(excluded.last_known_head, refs.last_known_head), "
            "registry_status='active', deleted_round=NULL, updated_at=excluded.updated_at",
            (
                key.project_key,
                key.kind,
                key.name,
                round_id,
                round_id,
                head_sha,
                registry_status,
                now,
            ),
        )
        self.conn.commit()

    def mark_ref_deleted(self, key: RefKey, round_id: str) -> None:
        self.conn.execute(
            "INSERT INTO refs (project_key, kind, name, first_seen_round, "
            "last_seen_round, last_known_head, registry_status, deleted_round, updated_at) "
            "VALUES (?, ?, ?, ?, ?, NULL, 'deleted_confirmed', ?, ?) "
            "ON CONFLICT(project_key, kind, name) DO UPDATE SET "
            "registry_status='deleted_confirmed', deleted_round=excluded.deleted_round, "
            "updated_at=excluded.updated_at",
            (
                key.project_key,
                key.kind,
                key.name,
                round_id,
                round_id,
                round_id,
                utc_now_iso(),
            ),
        )
        self.conn.commit()

    def get_registry_refs(self, project_key: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM refs WHERE project_key=? ORDER BY kind, name",
            (project_key,),
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ scans

    def ensure_scan(self, round_id: str, key: RefKey, ref_order: int) -> dict[str, Any]:
        """Create the scan row if missing; return the current row.

        An existing row (process restart) is never overwritten: the original
        ``start_head`` / pinned chain and the confirmed cursor are preserved.
        """
        now = utc_now_iso()
        self.conn.execute(
            "INSERT OR IGNORE INTO ref_scans (round_id, project_key, kind, name, "
            "ref_order, status, start_page, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'pending', 1, ?, ?)",
            (round_id, key.project_key, key.kind, key.name, ref_order, now, now),
        )
        self.conn.execute(
            "UPDATE ref_scans SET ref_order=?, updated_at=? "
            "WHERE round_id=? AND project_key=? AND kind=? AND name=?",
            (ref_order, now, round_id, key.project_key, key.kind, key.name),
        )
        self.conn.commit()
        return self.get_scan(round_id, key)  # type: ignore[return-value]

    def get_scan(self, round_id: str, key: RefKey) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM ref_scans WHERE round_id=? AND project_key=? AND kind=? AND name=?",
            (round_id, key.project_key, key.kind, key.name),
        ).fetchone()
        return dict(row) if row else None

    def list_scans(self, round_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM ref_scans WHERE round_id=? ORDER BY ref_order, rowid",
            (round_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def update_scan(self, round_id: str, key: RefKey, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = utc_now_iso()
        assignments = ", ".join(f"{col}=?" for col in fields)
        values: list[Any] = list(fields.values())
        values.extend(
            [round_id, key.project_key, key.kind, key.name]
        )
        self.conn.execute(
            f"UPDATE ref_scans SET {assignments} "
            "WHERE round_id=? AND project_key=? AND kind=? AND name=?",
            values,
        )
        self.conn.commit()

    def set_scan_start(
        self,
        round_id: str,
        key: RefKey,
        *,
        start_head: str,
        obs_seq: int,
        status: str = "running",
    ) -> None:
        """Record the resolved starting head/page only if not already set."""
        self.conn.execute(
            "UPDATE ref_scans SET start_head=COALESCE(start_head, ?), "
            "pinned_ref=COALESCE(pinned_ref, ?), start_page=1, "
            "first_obs_seq=COALESCE(first_obs_seq, ?), last_obs_seq=?, "
            "status=CASE WHEN status='pending' THEN ? ELSE status END, updated_at=? "
            "WHERE round_id=? AND project_key=? AND kind=? AND name=?",
            (
                start_head,
                start_head,
                obs_seq,
                obs_seq,
                status,
                utc_now_iso(),
                round_id,
                key.project_key,
                key.kind,
                key.name,
            ),
        )
        self.conn.commit()

    def advance_cursor(
        self,
        round_id: str,
        key: RefKey,
        page_no: int,
        last_success_sha: str | None,
        obs_seq: int,
    ) -> None:
        self.update_scan(
            round_id,
            key,
            last_success_page=page_no,
            last_success_sha=last_success_sha,
            last_obs_seq=obs_seq,
        )

    # ------------------------------------------------------------- observations

    def add_observation(
        self,
        round_id: str,
        obs_type: str,
        project_key: str,
        *,
        kind: str | None = None,
        ref_name: str | None = None,
        page: int | None = None,
        request_ref: str | None = None,
        head_sha: str | None = None,
        http_status: int | None = None,
        outcome: str = "ok",
        attempt: int | None = None,
        request_path: str | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        """Insert an ordered observation, allocating the round's next seq."""
        obs_id = uuid.uuid4().hex
        now = utc_now_iso()
        with self.conn:
            seq = self.conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM observations WHERE round_id=?",
                (round_id,),
            ).fetchone()[0]
            self.conn.execute(
                "INSERT INTO observations (obs_id, round_id, seq, obs_type, project_key, "
                "kind, ref_name, page, request_ref, head_sha, http_status, outcome, "
                "attempt, request_path, error, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    obs_id,
                    round_id,
                    seq,
                    obs_type,
                    project_key,
                    kind,
                    ref_name,
                    page,
                    request_ref,
                    head_sha,
                    http_status,
                    outcome,
                    attempt,
                    request_path,
                    error,
                    now,
                ),
            )
        return {"obs_id": obs_id, "seq": seq}

    def list_observations(self, round_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM observations WHERE round_id=? ORDER BY seq, rowid",
            (round_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def record_attempt(
        self,
        round_id: str | None,
        project_key: str,
        *,
        kind: str | None = None,
        ref_name: str | None = None,
        obs_type: str | None = None,
        page: int | None = None,
        attempt: int,
        outcome: str,
        http_status: int | None = None,
        error: str | None = None,
    ) -> None:
        self.conn.execute(
            "INSERT INTO http_attempts (round_id, project_key, kind, ref_name, obs_type, "
            "page, attempt, outcome, http_status, error, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                round_id,
                project_key,
                kind,
                ref_name,
                obs_type,
                page,
                attempt,
                outcome,
                http_status,
                error,
                utc_now_iso(),
            ),
        )
        self.conn.commit()

    def list_attempts(self, round_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM http_attempts WHERE round_id=? ORDER BY id", (round_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------ page batches

    @staticmethod
    def batch_key_for(
        round_id: str, key: RefKey, pinned_sha: str, page_no: int
    ) -> str:
        return f"{round_id}|{key.project_key}|{key.kind}|{key.name}|{pinned_sha}|p{page_no}"

    def save_page_batch(
        self,
        round_id: str,
        key: RefKey,
        pinned_sha: str,
        page_no: int,
        commits: list[dict[str, Any]],
        *,
        request_path: str | None = None,
        http_status: int = 200,
    ) -> PageBatchResult:
        """Persist one fetched page idempotently.

        The first call writes the observation, the raw batch payload, the
        de-duplicated commit rows and all provenance links in one
        transaction.  A repeated delivery of the same logical page
        (same natural batch key) returns the original observation and adds
        nothing.
        """
        batch_key = self.batch_key_for(round_id, key, pinned_sha, page_no)
        shas = [str(c["sha"]) for c in commits]
        now = utc_now_iso()

        with self.conn:
            existing = self.conn.execute(
                "SELECT obs_id FROM page_batches WHERE batch_key=?", (batch_key,)
            ).fetchone()
            if existing is not None:
                seq_row = self.conn.execute(
                    "SELECT seq FROM observations WHERE obs_id=?",
                    (existing["obs_id"],),
                ).fetchone()
                return PageBatchResult(
                    obs_id=existing["obs_id"],
                    seq=int(seq_row["seq"]) if seq_row else 0,
                    duplicated=True,
                    commit_shas=shas,
                )

            seq = self.conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM observations WHERE round_id=?",
                (round_id,),
            ).fetchone()[0]
            obs_id = uuid.uuid4().hex
            head_sha = shas[0] if shas else None
            self.conn.execute(
                "INSERT INTO observations (obs_id, round_id, seq, obs_type, project_key, "
                "kind, ref_name, page, request_ref, head_sha, http_status, outcome, "
                "attempt, request_path, error, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ok', NULL, ?, NULL, ?)",
                (
                    obs_id,
                    round_id,
                    seq,
                    "commits_page",
                    key.project_key,
                    key.kind,
                    key.name,
                    page_no,
                    pinned_sha,
                    head_sha,
                    http_status,
                    request_path,
                    now,
                ),
            )
            self.conn.execute(
                "INSERT INTO page_batches (batch_key, round_id, project_key, kind, name, "
                "pinned_sha, page_no, obs_id, payload_json, commit_shas_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    batch_key,
                    round_id,
                    key.project_key,
                    key.kind,
                    key.name,
                    pinned_sha,
                    page_no,
                    obs_id,
                    json.dumps(commits, ensure_ascii=False),
                    json.dumps(shas),
                    now,
                ),
            )
            for commit in commits:
                self._upsert_commit_locked(round_id, key.project_key, commit, now)
            for sha in shas:
                self.conn.execute(
                    "INSERT OR IGNORE INTO commit_provenance "
                    "(project_key, sha, round_id, obs_id, kind, ref_name, page, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        key.project_key,
                        sha,
                        round_id,
                        obs_id,
                        key.kind,
                        key.name,
                        page_no,
                        now,
                    ),
                )
        return PageBatchResult(
            obs_id=obs_id, seq=int(seq), duplicated=False, commit_shas=shas
        )

    def _upsert_commit_locked(
        self,
        round_id: str,
        project_key: str,
        commit: dict[str, Any],
        now: str,
    ) -> None:
        sha = str(commit["sha"])
        parent_ids = commit.get("parent_ids") or []
        self.conn.execute(
            "INSERT INTO commits (project_key, sha, short_id, title, author_name, "
            "author_email, authored_date, committed_date, message, parent_ids_json, "
            "first_seen_round, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(project_key, sha) DO UPDATE SET "
            "short_id=COALESCE(excluded.short_id, commits.short_id), "
            "title=COALESCE(excluded.title, commits.title), "
            "author_name=COALESCE(excluded.author_name, commits.author_name), "
            "author_email=COALESCE(excluded.author_email, commits.author_email), "
            "authored_date=COALESCE(excluded.authored_date, commits.authored_date), "
            "committed_date=COALESCE(excluded.committed_date, commits.committed_date), "
            "message=COALESCE(excluded.message, commits.message), "
            "parent_ids_json=COALESCE(excluded.parent_ids_json, commits.parent_ids_json)",
            (
                project_key,
                sha,
                commit.get("short_id"),
                commit.get("title"),
                commit.get("author_name"),
                commit.get("author_email"),
                commit.get("authored_date"),
                commit.get("committed_date"),
                commit.get("message"),
                json.dumps(list(parent_ids)),
                round_id,
                now,
            ),
        )

    def get_page_payload(self, batch_key: str) -> list[dict[str, Any]] | None:
        row = self.conn.execute(
            "SELECT payload_json FROM page_batches WHERE batch_key=?", (batch_key,)
        ).fetchone()
        return json.loads(row["payload_json"]) if row else None

    # ----------------------------------------------------------------- queries

    def list_commits_for_round(self, round_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT DISTINCT c.* FROM commits c "
            "JOIN commit_provenance p ON p.project_key=c.project_key AND p.sha=c.sha "
            "WHERE p.round_id=? ORDER BY c.committed_date IS NULL, c.committed_date, c.sha",
            (round_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def list_provenance_for_round(self, round_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT p.project_key, p.sha, p.round_id, p.obs_id, p.kind, p.ref_name, "
            "p.page, o.seq AS obs_seq, o.obs_type, o.head_sha AS obs_head_sha "
            "FROM commit_provenance p JOIN observations o ON o.obs_id=p.obs_id "
            "WHERE p.round_id=? ORDER BY o.seq, p.page, p.sha",
            (round_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def count_commits(self, project_key: str | None = None) -> int:
        if project_key is None:
            row = self.conn.execute("SELECT COUNT(*) AS n FROM commits").fetchone()
        else:
            row = self.conn.execute(
                "SELECT COUNT(*) AS n FROM commits WHERE project_key=?", (project_key,)
            ).fetchone()
        return int(row["n"])

    def all_commit_shas(self, project_key: str) -> set[str]:
        rows = self.conn.execute(
            "SELECT sha FROM commits WHERE project_key=?", (project_key,)
        ).fetchall()
        return {r["sha"] for r in rows}

    def attribution_tuples(self, round_id: str) -> set[tuple[str, str, str, int]]:
        """Natural attribution facts: (sha, kind, ref name, page)."""
        rows = self.conn.execute(
            "SELECT sha, kind, ref_name, page FROM commit_provenance WHERE round_id=?",
            (round_id,),
        ).fetchall()
        return {(r["sha"], r["kind"], r["ref_name"], int(r["page"])) for r in rows}

    def commit_row_count_for_round(self, round_id: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(DISTINCT project_key||'/'||sha) AS n FROM commit_provenance "
            "WHERE round_id=?",
            (round_id,),
        ).fetchone()
        return int(row["n"])
