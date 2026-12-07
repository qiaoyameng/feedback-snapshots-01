"""SQLite persistence for incremental issue collection.

Page commits and page confirmations are deliberately separate transactions:

* :meth:`StateStore.commit_page` stores observations and the page record.
* :meth:`StateStore.confirm_page` advances page confirmation state.

If a process exits after a commit but before confirmation, the page stays
``committed`` and is re-read when collection resumes. Observations are
deduplicated by ``(project, iid, updated_at, state)``, so replaying a page
neither creates duplicates nor rolls back an already confirmed state.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Sequence

__all__ = [
    "IssueRecord",
    "IssueState",
    "Observation",
    "ObservationStatus",
    "PageCommitResult",
    "PageRecord",
    "RunRecord",
    "SourceWindow",
    "StateStore",
    "timestamp_key",
]


class ObservationStatus(str, Enum):
    """How an observation relates to the selected issue state."""

    CURRENT = "current"
    PENDING = "pending"
    CONFIRMED = "confirmed"
    SUPERSEDED = "superseded"


@dataclass(frozen=True)
class IssueRecord:
    """A single issue read from a list page."""

    iid: int
    state: str
    updated_at: Any


@dataclass(frozen=True)
class Observation:
    id: int
    run_id: int
    project_id: str
    iid: int
    updated_at: Any
    updated_at_key: str
    state: str
    page: int | None
    position: int | None
    source: str
    confirmed_source: str | None
    confirmed_at: str | None
    selected: bool
    pending: bool
    confirmed: bool

    @property
    def status(self) -> ObservationStatus:
        if self.pending:
            return ObservationStatus.PENDING
        if self.selected and self.confirmed:
            return ObservationStatus.CONFIRMED
        if self.selected:
            return ObservationStatus.CURRENT
        return ObservationStatus.SUPERSEDED


@dataclass(frozen=True)
class IssueState:
    project_id: str
    iid: int
    updated_at: Any | None
    state: str | None
    pending: bool
    confirmed: bool
    selected_observation_id: int | None


@dataclass(frozen=True)
class SourceWindow:
    updated_after: Any | None = None
    updated_before: Any | None = None

    def as_query(self) -> dict[str, Any]:
        query: dict[str, Any] = {}
        if self.updated_after is not None:
            query["updated_after"] = self.updated_after
        if self.updated_before is not None:
            query["updated_before"] = self.updated_before
        return query

    def to_dict(self) -> dict[str, Any]:
        return {
            "updated_after": self.updated_after,
            "updated_before": self.updated_before,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SourceWindow:
        return cls(
            updated_after=data.get("updated_after"),
            updated_before=data.get("updated_before"),
        )


@dataclass(frozen=True)
class PageRecord:
    run_id: int
    project_id: str
    page: int
    status: str
    next_page: int | None
    next_url: str | None
    confirmed_count: int


@dataclass(frozen=True)
class PageCommitResult:
    page: PageRecord
    added_observations: int
    pending_iids: tuple[int, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class RunRecord:
    run_id: int
    status: str
    window: SourceWindow
    projects: tuple[str, ...]


def timestamp_key(value: Any) -> str:
    """Return a sortable key for an ``updated_at`` value.

    GitLab normally returns ISO-8601 strings, while stand-ins and tests often
    use integers. Both are normalized to a numeric key. Strings that cannot be
    parsed are kept as strings so that they still sort deterministically.
    """

    if isinstance(value, bool):
        raise TypeError("updated_at cannot be a boolean")
    if isinstance(value, (int, float)):
        return f"n:{float(value):030.9f}"
    if isinstance(value, datetime):
        return f"n:{value.timestamp():030.9f}"

    text = str(value).strip()
    if not text:
        raise ValueError("updated_at cannot be empty")
    try:
        return f"n:{float(text):030.9f}"
    except ValueError:
        pass

    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return f"s:{text}"
    return f"n:{parsed.timestamp():030.9f}"


def _encode(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def _decode(value: str | None) -> Any:
    if value is None:
        return None
    return json.loads(value)


def _now() -> str:
    return datetime.now().isoformat()


_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    status TEXT NOT NULL CHECK (status IN ('open', 'closed')),
    updated_after TEXT,
    updated_before TEXT,
    projects TEXT NOT NULL,
    created_at TEXT NOT NULL,
    closed_at TEXT
);

CREATE TABLE IF NOT EXISTS project_runs (
    run_id INTEGER NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    project_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'done')),
    pages_confirmed INTEGER NOT NULL DEFAULT 0,
    completed_at TEXT,
    PRIMARY KEY (run_id, project_id)
);

CREATE TABLE IF NOT EXISTS pages (
    run_id INTEGER NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    project_id TEXT NOT NULL,
    page INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('committed', 'confirmed')),
    next_page INTEGER,
    next_url TEXT,
    confirmed_count INTEGER NOT NULL DEFAULT 0,
    committed_at TEXT NOT NULL,
    confirmed_at TEXT,
    PRIMARY KEY (run_id, project_id, page)
);

CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    project_id TEXT NOT NULL,
    iid INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    updated_at_key TEXT NOT NULL,
    state TEXT NOT NULL,
    page INTEGER,
    position INTEGER,
    source TEXT NOT NULL CHECK (source IN ('list', 'get')),
    confirmed_source TEXT,
    confirmed_at TEXT,
    selected INTEGER NOT NULL DEFAULT 0,
    pending INTEGER NOT NULL DEFAULT 0,
    confirmed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE (project_id, iid, updated_at_key, state)
);

CREATE INDEX IF NOT EXISTS observations_issue
    ON observations (project_id, iid, updated_at_key);

CREATE TABLE IF NOT EXISTS issue_states (
    project_id TEXT NOT NULL,
    iid INTEGER NOT NULL,
    selected_observation_id INTEGER REFERENCES observations(id),
    updated_at TEXT,
    updated_at_key TEXT,
    state TEXT,
    pending INTEGER NOT NULL DEFAULT 0,
    confirmed INTEGER NOT NULL DEFAULT 0,
    updated_run_id INTEGER NOT NULL,
    PRIMARY KEY (project_id, iid)
);

CREATE TABLE IF NOT EXISTS metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class StateStore:
    """Durable state for the incremental issue collector."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        self.connection = sqlite3.connect(self.path)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.executescript(_SCHEMA)
        self.connection.commit()

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> StateStore:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    # Source window ----------------------------------------------------------

    def save_source_window(self, window: SourceWindow) -> None:
        with self.connection:
            self.connection.execute(
                """
                INSERT INTO metadata (key, value) VALUES ('source_window', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (_encode(window.to_dict()),),
            )

    def saved_source_window(self) -> SourceWindow | None:
        row = self.connection.execute(
            "SELECT value FROM metadata WHERE key = 'source_window'"
        ).fetchone()
        return SourceWindow.from_dict(json.loads(row["value"])) if row else None

    # Runs and project progress ----------------------------------------------

    def open_run(self, projects: Sequence[str], window: SourceWindow) -> RunRecord:
        project_ids = tuple(sorted({str(project_id) for project_id in projects}))
        if not project_ids:
            raise ValueError("at least one project is required")
        with self.connection:
            cursor = self.connection.execute(
                """
                INSERT INTO runs (status, updated_after, updated_before, projects,
                                  created_at)
                VALUES ('open', ?, ?, ?, ?)
                """,
                (
                    _encode(window.updated_after),
                    _encode(window.updated_before),
                    _encode(list(project_ids)),
                    _now(),
                ),
            )
            run_id = int(cursor.lastrowid or 0)
            for project_id in project_ids:
                self.connection.execute(
                    """
                    INSERT INTO project_runs (run_id, project_id, status)
                    VALUES (?, ?, 'pending')
                    """,
                    (run_id, project_id),
                )
        return self.get_run(run_id)

    def get_run(self, run_id: int) -> RunRecord:
        row = self.connection.execute(
            "SELECT * FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"unknown run_id {run_id}")
        return RunRecord(
            run_id=int(row["run_id"]),
            status=row["status"],
            window=SourceWindow(
                updated_after=_decode(row["updated_after"]),
                updated_before=_decode(row["updated_before"]),
            ),
            projects=tuple(json.loads(row["projects"])),
        )

    def open_runs(self) -> list[RunRecord]:
        rows = self.connection.execute(
            "SELECT run_id FROM runs WHERE status = 'open' ORDER BY run_id"
        ).fetchall()
        return [self.get_run(int(row["run_id"])) for row in rows]

    def last_run(self) -> RunRecord | None:
        row = self.connection.execute(
            "SELECT run_id FROM runs ORDER BY run_id DESC LIMIT 1"
        ).fetchone()
        return self.get_run(int(row["run_id"])) if row else None

    def close_run(self, run_id: int) -> None:
        with self.connection:
            self.connection.execute(
                "UPDATE runs SET status = 'closed', closed_at = ? WHERE run_id = ?",
                (_now(), run_id),
            )

    def project_run_status(self, run_id: int, project_id: str) -> str:
        row = self.connection.execute(
            """
            SELECT status FROM project_runs
            WHERE run_id = ? AND project_id = ?
            """,
            (run_id, str(project_id)),
        ).fetchone()
        if row is None:
            raise KeyError(f"project {project_id!r} is not part of run {run_id}")
        return str(row["status"])

    def mark_project_done(self, run_id: int, project_id: str) -> None:
        with self.connection:
            self.connection.execute(
                """
                UPDATE project_runs
                SET status = 'done', completed_at = ?
                WHERE run_id = ? AND project_id = ? AND status = 'pending'
                """,
                (_now(), run_id, str(project_id)),
            )

    def run_is_complete(self, run_id: int) -> bool:
        row = self.connection.execute(
            """
            SELECT COUNT(*) AS pending FROM project_runs
            WHERE run_id = ? AND status = 'pending'
            """,
            (run_id,),
        ).fetchone()
        return bool(row is None or row["pending"] == 0)

    # Pages ------------------------------------------------------------------

    def get_page(self, run_id: int, project_id: str, page: int) -> PageRecord | None:
        row = self.connection.execute(
            """
            SELECT * FROM pages
            WHERE run_id = ? AND project_id = ? AND page = ?
            """,
            (run_id, str(project_id), page),
        ).fetchone()
        return self._page_from_row(row) if row else None

    def pages_for(
        self, run_id: int | None = None, project_id: str | None = None
    ) -> list[PageRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if run_id is not None:
            clauses.append("run_id = ?")
            params.append(run_id)
        if project_id is not None:
            clauses.append("project_id = ?")
            params.append(str(project_id))
        query = "SELECT * FROM pages"
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY run_id, project_id, page"
        rows = self.connection.execute(query, params).fetchall()
        return [self._page_from_row(row) for row in rows]

    def last_confirmed_page(self, run_id: int, project_id: str) -> int:
        row = self.connection.execute(
            """
            SELECT MAX(page) AS page FROM pages
            WHERE run_id = ? AND project_id = ? AND status = 'confirmed'
            """,
            (run_id, str(project_id)),
        ).fetchone()
        return int(row["page"]) if row and row["page"] is not None else 0

    def unconfirmed_pages(self, run_id: int, project_id: str) -> list[PageRecord]:
        rows = self.connection.execute(
            """
            SELECT * FROM pages
            WHERE run_id = ? AND project_id = ? AND status = 'committed'
            ORDER BY page
            """,
            (run_id, str(project_id)),
        ).fetchall()
        return [self._page_from_row(row) for row in rows]

    @staticmethod
    def _page_from_row(row: sqlite3.Row) -> PageRecord:
        return PageRecord(
            run_id=int(row["run_id"]),
            project_id=row["project_id"],
            page=int(row["page"]),
            status=row["status"],
            next_page=int(row["next_page"]) if row["next_page"] is not None else None,
            next_url=row["next_url"],
            confirmed_count=int(row["confirmed_count"]),
        )

    def commit_page(
        self,
        run_id: int,
        project_id: str,
        page: int,
        records: Iterable[IssueRecord],
        *,
        next_page: int | None,
        next_url: str | None = None,
    ) -> PageCommitResult:
        """Store observations and the page record in one transaction."""

        if page < 1:
            raise ValueError("page numbers start at 1")

        project_id = str(project_id)
        added = 0
        pending_iids: set[int] = set()

        with self.connection:
            for position, record in enumerate(records, start=1):
                key = timestamp_key(record.updated_at)
                cursor = self.connection.execute(
                    """
                    INSERT OR IGNORE INTO observations
                        (run_id, project_id, iid, updated_at, updated_at_key,
                         state, page, position, source, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'list', ?)
                    """,
                    (
                        run_id,
                        project_id,
                        int(record.iid),
                        _encode(record.updated_at),
                        key,
                        str(record.state),
                        page,
                        position,
                        _now(),
                    ),
                )
                if cursor.rowcount:
                    added += 1
                else:
                    # Keep the page and position of the first observation.
                    # Fill them in if the row was first seen via a lookup.
                    self.connection.execute(
                        """
                        UPDATE observations
                        SET page = COALESCE(page, ?), position = COALESCE(position, ?)
                        WHERE project_id = ? AND iid = ?
                          AND updated_at_key = ? AND state = ?
                        """,
                        (
                            page,
                            position,
                            project_id,
                            int(record.iid),
                            key,
                            str(record.state),
                        ),
                    )
                if self._resolve_issue(
                    self.connection, project_id, int(record.iid), run_id
                ):
                    pending_iids.add(int(record.iid))

            page_row = self.connection.execute(
                """
                SELECT status FROM pages
                WHERE run_id = ? AND project_id = ? AND page = ?
                """,
                (run_id, project_id, page),
            ).fetchone()
            if page_row is None:
                self.connection.execute(
                    """
                    INSERT INTO pages
                        (run_id, project_id, page, status, next_page, next_url,
                         committed_at)
                    VALUES (?, ?, ?, 'committed', ?, ?, ?)
                    """,
                    (run_id, project_id, page, next_page, next_url, _now()),
                )
            elif page_row["status"] == "committed":
                self.connection.execute(
                    """
                    UPDATE pages SET next_page = ?, next_url = ?
                    WHERE run_id = ? AND project_id = ? AND page = ?
                      AND status = 'committed'
                    """,
                    (next_page, next_url, run_id, project_id, page),
                )

        page_record = self.get_page(run_id, project_id, page)
        if page_record is None:  # pragma: no cover - defensive
            raise RuntimeError("page record was not stored")
        return PageCommitResult(
            page=page_record,
            added_observations=added,
            pending_iids=tuple(sorted(pending_iids)),
        )

    def confirm_page(self, run_id: int, project_id: str, page: int) -> bool:
        """Confirm a page exactly once.

        Returns ``True`` only when this call moved the page from ``committed``
        to ``confirmed``.
        """

        project_id = str(project_id)
        with self.connection:
            row = self.connection.execute(
                """
                SELECT status FROM pages
                WHERE run_id = ? AND project_id = ? AND page = ?
                """,
                (run_id, project_id, page),
            ).fetchone()
            if row is None:
                raise KeyError(
                    f"page {page} for project {project_id!r} is not committed"
                )
            if row["status"] == "confirmed":
                return False
            cursor = self.connection.execute(
                """
                UPDATE pages
                SET status = 'confirmed', confirmed_count = 1, confirmed_at = ?
                WHERE run_id = ? AND project_id = ? AND page = ?
                  AND status = 'committed'
                """,
                (_now(), run_id, project_id, page),
            )
            if cursor.rowcount == 0:
                return False
            self.connection.execute(
                """
                UPDATE project_runs SET pages_confirmed = pages_confirmed + 1
                WHERE run_id = ? AND project_id = ?
                """,
                (run_id, project_id),
            )
        return True

    # Observations and issue selection ---------------------------------------

    def apply_get(
        self,
        run_id: int,
        project_id: str,
        iid: int,
        *,
        state: str,
        updated_at: Any,
    ) -> IssueState:
        """Record a single-issue lookup and confirm the state it returned.

        A lookup only confirms the state it observes. If an equal-timestamp
        state was already confirmed, a conflicting lookup at the same
        timestamp is recorded but cannot replace the previous confirmation.
        """

        project_id = str(project_id)
        iid = int(iid)
        key = timestamp_key(updated_at)

        with self.connection:
            confirmed = self.connection.execute(
                """
                SELECT state, updated_at_key FROM observations
                WHERE project_id = ? AND iid = ? AND confirmed = 1
                ORDER BY updated_at_key DESC, id DESC
                LIMIT 1
                """,
                (project_id, iid),
            ).fetchone()
            # Only a lookup carrying a later timestamp may replace a
            # confirmed state. At the same timestamp a different state is
            # recorded but does not become the confirmed selection.
            conflict = (
                confirmed is not None
                and str(confirmed["state"]) != str(state)
                and key <= str(confirmed["updated_at_key"])
            )
            row = self.connection.execute(
                """
                SELECT id FROM observations
                WHERE project_id = ? AND iid = ?
                  AND updated_at_key = ? AND state = ?
                """,
                (project_id, iid, key, str(state)),
            ).fetchone()
            if row is not None:
                if not conflict:
                    self.connection.execute(
                        """
                        UPDATE observations
                        SET confirmed = 1, confirmed_source = 'get',
                            confirmed_at = ?
                        WHERE id = ?
                        """,
                        (_now(), int(row["id"])),
                    )
            else:
                self.connection.execute(
                    """
                    INSERT INTO observations
                        (run_id, project_id, iid, updated_at, updated_at_key,
                         state, source, confirmed_source, confirmed, confirmed_at,
                         created_at)
                    VALUES (?, ?, ?, ?, ?, ?, 'get', 'get', ?, ?, ?)
                    """,
                    (
                        run_id,
                        project_id,
                        iid,
                        _encode(updated_at),
                        key,
                        str(state),
                        0 if conflict else 1,
                        None if conflict else _now(),
                        _now(),
                    ),
                )
            self._resolve_issue(self.connection, project_id, iid, run_id)

        issue = self.get_issue(project_id, iid)
        if issue is None:  # pragma: no cover - defensive
            raise RuntimeError("issue state was not stored")
        return issue

    def observations_for(self, project_id: str, iid: int) -> list[Observation]:
        rows = self.connection.execute(
            """
            SELECT * FROM observations
            WHERE project_id = ? AND iid = ?
            ORDER BY updated_at_key, id
            """,
            (str(project_id), int(iid)),
        ).fetchall()
        return [self._observation_from_row(row) for row in rows]

    def observations_for_run(
        self, run_id: int, project_id: str | None = None
    ) -> list[Observation]:
        if project_id is None:
            rows = self.connection.execute(
                "SELECT * FROM observations WHERE run_id = ? ORDER BY id", (run_id,)
            ).fetchall()
        else:
            rows = self.connection.execute(
                """
                SELECT * FROM observations
                WHERE run_id = ? AND project_id = ?
                ORDER BY project_id, iid, updated_at_key, id
                """,
                (run_id, str(project_id)),
            ).fetchall()
        return [self._observation_from_row(row) for row in rows]

    @staticmethod
    def _observation_from_row(row: sqlite3.Row) -> Observation:
        return Observation(
            id=int(row["id"]),
            run_id=int(row["run_id"]),
            project_id=row["project_id"],
            iid=int(row["iid"]),
            updated_at=_decode(row["updated_at"]),
            updated_at_key=row["updated_at_key"],
            state=row["state"],
            page=int(row["page"]) if row["page"] is not None else None,
            position=int(row["position"]) if row["position"] is not None else None,
            source=row["source"],
            confirmed_source=row["confirmed_source"],
            confirmed_at=row["confirmed_at"],
            selected=bool(row["selected"]),
            pending=bool(row["pending"]),
            confirmed=bool(row["confirmed"]),
        )

    def get_issue(self, project_id: str, iid: int) -> IssueState | None:
        row = self.connection.execute(
            """
            SELECT * FROM issue_states WHERE project_id = ? AND iid = ?
            """,
            (str(project_id), int(iid)),
        ).fetchone()
        if row is None:
            return None
        return IssueState(
            project_id=row["project_id"],
            iid=int(row["iid"]),
            updated_at=_decode(row["updated_at"]),
            state=row["state"],
            pending=bool(row["pending"]),
            confirmed=bool(row["confirmed"]),
            selected_observation_id=(
                int(row["selected_observation_id"])
                if row["selected_observation_id"] is not None
                else None
            ),
        )

    def pending_issues(self, project_id: str | None = None) -> list[IssueState]:
        query = "SELECT project_id, iid FROM issue_states WHERE pending = 1"
        params: tuple[Any, ...] = ()
        if project_id is not None:
            query += " AND project_id = ?"
            params = (str(project_id),)
        query += " ORDER BY project_id, iid"
        rows = self.connection.execute(query, params).fetchall()
        return [
            state
            for state in (
                self.get_issue(row["project_id"], int(row["iid"])) for row in rows
            )
            if state is not None
        ]

    def _resolve_issue(
        self,
        connection: sqlite3.Connection,
        project_id: str,
        iid: int,
        run_id: int,
    ) -> bool:
        """Recompute the selected state for one issue.

        Returns ``True`` when the issue remains ambiguous (several states share
        the latest timestamp and no lookup has confirmed one of them).
        """

        rows = connection.execute(
            """
            SELECT id, updated_at, updated_at_key, state, confirmed
            FROM observations
            WHERE project_id = ? AND iid = ?
            ORDER BY updated_at_key DESC, id DESC
            """,
            (project_id, iid),
        ).fetchall()
        if not rows:
            return False

        latest_key = rows[0]["updated_at_key"]
        latest = [row for row in rows if row["updated_at_key"] == latest_key]
        confirmed_rows = [row for row in rows if row["confirmed"]]
        pending: bool

        if confirmed_rows:
            confirmed_key = max(row["updated_at_key"] for row in confirmed_rows)
            latest_confirmed = [
                row for row in confirmed_rows if row["updated_at_key"] == confirmed_key
            ]
            if latest_key <= confirmed_key:
                # Selected rows are the confirmed observations at the latest
                # confirmed timestamp. Equal-timestamp rows that merely repeat
                # an earlier observation stay superseded.
                selected_key = confirmed_key
                selected_rows = latest_confirmed
                states = {row["state"] for row in latest_confirmed}
                pending = len(states) > 1
            else:
                # Only a later timestamp can replace a confirmed state. When
                # several later states tie, all remain selected and pending.
                selected_key = latest_key
                selected_rows = latest
                states = {row["state"] for row in selected_rows}
                pending = len(states) > 1
        else:
            selected_key = latest_key
            selected_rows = latest
            states = {row["state"] for row in selected_rows}
            pending = len(states) > 1

        connection.execute(
            """
            UPDATE observations SET selected = 0, pending = 0
            WHERE project_id = ? AND iid = ?
            """,
            (project_id, iid),
        )
        selected_ids = [int(row["id"]) for row in selected_rows]
        placeholders = ",".join("?" for _ in selected_ids)
        connection.execute(
            f"""
            UPDATE observations SET selected = 1, pending = ?
            WHERE id IN ({placeholders})
            """,
            [1 if pending else 0, *selected_ids],
        )

        selected_id = selected_ids[0] if len(selected_ids) == 1 else None
        selected_state = selected_rows[0]["state"] if len(selected_rows) == 1 else None
        selected_updated_at = (
            _decode(selected_rows[0]["updated_at"]) if len(selected_rows) == 1 else None
        )
        # Pending issues retain the timestamp they are pending on, even though
        # there is no single selected state.
        issue_updated_at = (
            selected_updated_at
            if len(selected_rows) == 1
            else _decode(selected_rows[0]["updated_at"])
        )

        connection.execute(
            """
            INSERT INTO issue_states
                (project_id, iid, selected_observation_id, updated_at,
                 updated_at_key, state, pending, confirmed, updated_run_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(project_id, iid) DO UPDATE SET
                selected_observation_id = excluded.selected_observation_id,
                updated_at = excluded.updated_at,
                updated_at_key = excluded.updated_at_key,
                state = excluded.state,
                pending = excluded.pending,
                confirmed = excluded.confirmed,
                updated_run_id = excluded.updated_run_id
            """,
            (
                project_id,
                iid,
                selected_id,
                _encode(issue_updated_at),
                selected_key,
                selected_state,
                1 if pending else 0,
                1
                if selected_id is not None
                and len(selected_rows) == 1
                and selected_rows[0]["confirmed"]
                else 0,
                run_id,
            ),
        )
        return pending
