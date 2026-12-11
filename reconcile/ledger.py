"""Build, publish and re-open SQLite reconciliation ledgers.

A ledger database holds a single ``ledger_entries`` table, a ``daily`` view
(the query entry point) and a small provenance schema
(``report_issues`` / ``report_issue_sources``).  Published report issues are
immutable snapshots: the total recorded in an issue never changes when more
ledger rows are booked, while each new issue version recomputes the total and
its source rows.

Only the Python standard library is required.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, List, Mapping, Optional, Tuple

FORMAT = "1"
VIEW_NAME = "daily"

_SCHEMA = """
CREATE TABLE ledger_entries (
    entry_id    TEXT NOT NULL,
    booked_at   TEXT NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('confirmed', 'estimated')),
    amount      INTEGER NOT NULL,
    PRIMARY KEY (entry_id)
);

CREATE VIEW daily AS
SELECT rowid AS rowid, entry_id, booked_at, status, amount
FROM ledger_entries
ORDER BY entry_id;

CREATE TABLE report_issues (
    issue_code   TEXT NOT NULL,
    version      INTEGER NOT NULL,
    database_name TEXT NOT NULL,
    published_at TEXT NOT NULL,
    source_sql   TEXT NOT NULL,
    total        INTEGER NOT NULL,
    row_count    INTEGER NOT NULL,
    fingerprint  TEXT NOT NULL,
    PRIMARY KEY (issue_code, version)
);

CREATE TABLE report_issue_sources (
    issue_code TEXT NOT NULL,
    version    INTEGER NOT NULL,
    rowid      INTEGER NOT NULL,
    entry_id   TEXT NOT NULL,
    booked_at  TEXT NOT NULL,
    status     TEXT NOT NULL,
    amount     INTEGER NOT NULL,
    PRIMARY KEY (issue_code, version, rowid),
    FOREIGN KEY (issue_code, version) REFERENCES report_issues (issue_code, version)
);
"""

_DAILY_SQL = (
    "CREATE VIEW daily AS\n"
    "SELECT rowid AS rowid, entry_id, booked_at, status, amount\n"
    "FROM ledger_entries\n"
    "ORDER BY entry_id"
)


class ReconcileError(Exception):
    """Base class for reconciliation errors."""


class DuplicateIssueError(ReconcileError):
    """An issue with this code and version was already published."""


class IssueNotFoundError(ReconcileError):
    """The requested report issue does not exist."""


class ProvenanceMismatchError(ReconcileError):
    """A reopened export no longer matches the real database evidence."""


@dataclass(frozen=True)
class SourceRow:
    """One underlying ledger row captured by a published issue."""

    rowid: int
    entry_id: str
    booked_at: str
    status: str
    amount: int

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "SourceRow":
        return cls(
            rowid=int(data["rowid"]),
            entry_id=str(data["entry_id"]),
            booked_at=str(data["booked_at"]),
            status=str(data["status"]),
            amount=int(data["amount"]),
        )

    def as_dict(self) -> dict:
        return {
            "rowid": self.rowid,
            "entry_id": self.entry_id,
            "booked_at": self.booked_at,
            "status": self.status,
            "amount": self.amount,
        }


@dataclass(frozen=True)
class ExportIssue:
    """A portable, re-openable snapshot of one published report issue."""

    format: str
    issue_code: str
    version: int
    database_name: str
    database_path: str
    published_at: str
    source_sql: str
    view_name: str
    total: int
    row_count: int
    fingerprint: str
    source_rows: Tuple[SourceRow, ...] = field(default_factory=tuple)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ExportIssue":
        rows = tuple(SourceRow.from_mapping(row) for row in data["source_rows"])
        return cls(
            format=str(data.get("format", FORMAT)),
            issue_code=str(data["issue_code"]),
            version=int(data["version"]),
            database_name=str(data["database_name"]),
            database_path=str(data["database_path"]),
            published_at=str(data["published_at"]),
            source_sql=str(data["source_sql"]),
            view_name=str(data.get("view_name", VIEW_NAME)),
            total=int(data["total"]),
            row_count=int(data["row_count"]),
            fingerprint=str(data["fingerprint"]),
            source_rows=rows,
        )

    def as_dict(self) -> dict:
        return {
            "format": self.format,
            "issue_code": self.issue_code,
            "version": self.version,
            "database_name": self.database_name,
            "database_path": self.database_path,
            "published_at": self.published_at,
            "source_sql": self.source_sql,
            "view_name": self.view_name,
            "total": self.total,
            "row_count": self.row_count,
            "fingerprint": self.fingerprint,
            "source_rows": [row.as_dict() for row in self.source_rows],
        }


@dataclass(frozen=True)
class AttachedDatabase:
    """A database attached through ``ATTACH DATABASE``."""

    schema_name: str
    file_path: str
    has_daily: bool
    daily_sql: Optional[str]
    daily_type: Optional[str]


def source_select() -> str:
    """Return the source SQL every ``daily`` view is defined from."""

    return _DAILY_SQL


def source_set_fingerprint(rows: Iterable[SourceRow]) -> str:
    """Stable fingerprint of an ordered set of underlying ledger rows."""

    payload = json.dumps(
        [row.as_dict() for row in rows], sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def issue_fingerprint(
    database_name: str,
    issue_code: str,
    version: int,
    rows: Iterable[SourceRow],
) -> str:
    """Fingerprint tying an issue to its database, version and source rows."""

    payload = {
        "database_name": database_name,
        "issue_code": issue_code,
        "version": version,
        "source_rows": [row.as_dict() for row in rows],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


def build_ledger(path: os.PathLike[str] | str, database_name: str) -> "LedgerDatabase":
    """Create a fresh ledger database, replacing any file at ``path``."""

    path = os.fspath(path)
    if os.path.exists(path):
        os.remove(path)
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.executescript(_SCHEMA)
    connection.execute(
        "CREATE TABLE IF NOT EXISTS ledger_metadata "
        "(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
    connection.execute(
        "INSERT INTO ledger_metadata (key, value) VALUES (?, ?)",
        ("database_name", database_name),
    )
    connection.execute(
        "INSERT INTO ledger_metadata (key, value) VALUES (?, ?)",
        ("format", FORMAT),
    )
    connection.commit()
    return LedgerDatabase(path, connection=connection)


class LedgerDatabase:
    """A writable reconciliation ledger backed by one SQLite file."""

    def __init__(
        self,
        path: os.PathLike[str] | str,
        connection: Optional[sqlite3.Connection] = None,
    ) -> None:
        self.path = os.path.abspath(os.fspath(path))
        self._owns_connection = connection is None
        self._connection = connection or sqlite3.connect(self.path)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")

    def __enter__(self) -> "LedgerDatabase":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_connection:
            self._connection.close()

    @property
    def connection(self) -> sqlite3.Connection:
        return self._connection

    @property
    def database_name(self) -> str:
        row = self._connection.execute(
            "SELECT value FROM ledger_metadata WHERE key = 'database_name'"
        ).fetchone()
        return str(row["value"])

    def book(
        self,
        entry_id: str,
        booked_at: str,
        status: str,
        amount: int,
    ) -> SourceRow:
        """Insert one ledger row and return it with its SQLite ``rowid``."""

        if status not in ("confirmed", "estimated"):
            raise ValueError("status must be 'confirmed' or 'estimated'")
        self._connection.execute(
            "INSERT INTO ledger_entries (entry_id, booked_at, status, amount) "
            "VALUES (?, ?, ?, ?)",
            (entry_id, booked_at, status, int(amount)),
        )
        self._connection.commit()
        row = self._connection.execute(
            "SELECT rowid, entry_id, booked_at, status, amount "
            "FROM ledger_entries WHERE entry_id = ?",
            (entry_id,),
        ).fetchone()
        return _source_row(row)

    def daily_rows(self) -> List[SourceRow]:
        """Return every row currently visible through the ``daily`` view."""

        rows = self._connection.execute(
            "SELECT rowid, entry_id, booked_at, status, amount FROM daily "
            "ORDER BY rowid"
        ).fetchall()
        return [_source_row(row) for row in rows]

    def daily_total(self) -> int:
        row = self._connection.execute(
            "SELECT COALESCE(SUM(amount), 0) AS total FROM daily"
        ).fetchone()
        return int(row["total"])

    def list_issues(self) -> List[Tuple[str, int]]:
        rows = self._connection.execute(
            "SELECT issue_code, version FROM report_issues ORDER BY issue_code, version"
        ).fetchall()
        return [(str(row["issue_code"]), int(row["version"])) for row in rows]

    def latest_version(self, issue_code: str) -> Optional[int]:
        row = self._connection.execute(
            "SELECT MAX(version) AS version FROM report_issues WHERE issue_code = ?",
            (issue_code,),
        ).fetchone()
        value = row["version"]
        return None if value is None else int(value)

    def publish_issue(
        self,
        issue_code: str,
        published_at: str,
        version: Optional[int] = None,
    ) -> ExportIssue:
        """Freeze the current ``daily`` rows as a new immutable issue version."""

        existing = self.latest_version(issue_code)
        if version is None:
            version = 1 if existing is None else existing + 1
        elif existing is not None and version <= existing:
            raise DuplicateIssueError(
                f"{issue_code} version {version} already exists "
                f"(latest is {existing})"
            )

        rows = self.daily_rows()
        total = sum(row.amount for row in rows)
        fingerprint = issue_fingerprint(
            self.database_name, issue_code, version, rows
        )
        self._connection.execute(
            "INSERT INTO report_issues (issue_code, version, database_name, "
            "published_at, source_sql, total, row_count, fingerprint) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                issue_code,
                version,
                self.database_name,
                published_at,
                _DAILY_SQL,
                total,
                len(rows),
                fingerprint,
            ),
        )
        self._connection.executemany(
            "INSERT INTO report_issue_sources (issue_code, version, rowid, "
            "entry_id, booked_at, status, amount) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    issue_code,
                    version,
                    row.rowid,
                    row.entry_id,
                    row.booked_at,
                    row.status,
                    row.amount,
                )
                for row in rows
            ],
        )
        self._connection.commit()
        return ExportIssue(
            format=FORMAT,
            issue_code=issue_code,
            version=version,
            database_name=self.database_name,
            database_path=self.path,
            published_at=published_at,
            source_sql=_DAILY_SQL,
            view_name=VIEW_NAME,
            total=total,
            row_count=len(rows),
            fingerprint=fingerprint,
            source_rows=tuple(rows),
        )

    def load_issue(
        self, issue_code: str, version: Optional[int] = None
    ) -> ExportIssue:
        """Read a published issue, including the rows it originally used."""

        if version is None:
            version = self.latest_version(issue_code)
            if version is None:
                raise IssueNotFoundError(f"no issue named {issue_code!r}")
        header = self._connection.execute(
            "SELECT * FROM report_issues WHERE issue_code = ? AND version = ?",
            (issue_code, version),
        ).fetchone()
        if header is None:
            raise IssueNotFoundError(f"no issue {issue_code!r} version {version}")
        rows = self._connection.execute(
            "SELECT rowid, entry_id, booked_at, status, amount "
            "FROM report_issue_sources WHERE issue_code = ? AND version = ? "
            "ORDER BY rowid",
            (issue_code, version),
        ).fetchall()
        source_rows = tuple(_source_row(row) for row in rows)
        return ExportIssue(
            format=FORMAT,
            issue_code=str(header["issue_code"]),
            version=int(header["version"]),
            database_name=str(header["database_name"]),
            database_path=self.path,
            published_at=str(header["published_at"]),
            source_sql=str(header["source_sql"]),
            view_name=VIEW_NAME,
            total=int(header["total"]),
            row_count=int(header["row_count"]),
            fingerprint=str(header["fingerprint"]),
            source_rows=source_rows,
        )

    def explain_issue(
        self, issue_code: str, version: Optional[int] = None
    ) -> dict:
        """Return the full stored provenance of one issue."""

        issue = self.load_issue(issue_code, version)
        return {
            "database_name": issue.database_name,
            "database_path": issue.database_path,
            "issue_code": issue.issue_code,
            "version": issue.version,
            "published_at": issue.published_at,
            "view_name": issue.view_name,
            "source_sql": issue.source_sql,
            "total": issue.total,
            "row_count": issue.row_count,
            "fingerprint": issue.fingerprint,
            "source_rows": [row.as_dict() for row in issue.source_rows],
        }


def export_issue_file(
    ledger: LedgerDatabase,
    issue_code: str,
    version: Optional[int],
    out_path: os.PathLike[str] | str,
) -> Path:
    """Export one published issue as a portable JSON file."""

    issue = ledger.load_issue(issue_code, version)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(issue.as_dict(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return out_path


def reopen_file(
    export_path: os.PathLike[str] | str,
    database_path: Optional[os.PathLike[str] | str] = None,
) -> ExportIssue:
    """Read an export file back without touching any database."""

    data = json.loads(Path(export_path).read_text(encoding="utf-8"))
    issue = ExportIssue.from_dict(data)
    if database_path is not None:
        return _with_database_path(issue, os.path.abspath(os.fspath(database_path)))
    return issue


def _with_database_path(issue: ExportIssue, database_path: str) -> ExportIssue:
    data = issue.as_dict()
    data["database_path"] = database_path
    return ExportIssue.from_dict(data)


def verify_issue(
    export: ExportIssue,
    database_path: Optional[os.PathLike[str] | str] = None,
) -> dict:
    """Re-open an export against the real database and prove every claim.

    The check is deliberately strict:

    * the database must publish under the same real database name;
    * the same issue/version must exist there with the same total and
      fingerprint;
    * every captured source row must still resolve, by ``rowid`` and values,
      to the same underlying ledger row;
    * the stored source SQL must still be the definition of the ``daily``
      view.

    A report from the comparison database therefore fails verification
    against the official database even when the totals are identical.
    """

    db_path = os.path.abspath(
        os.fspath(database_path)
        if database_path is not None
        else export.database_path
    )
    if not os.path.exists(db_path):
        raise ProvenanceMismatchError(f"database not found: {db_path}")

    ledger = LedgerDatabase(db_path)
    try:
        if ledger.database_name != export.database_name:
            raise ProvenanceMismatchError(
                f"export names database {export.database_name!r} but "
                f"{db_path} is {ledger.database_name!r}"
            )
        try:
            stored = ledger.load_issue(export.issue_code, export.version)
        except IssueNotFoundError as exc:
            raise ProvenanceMismatchError(str(exc)) from exc

        for label, expected, actual in (
            ("total", export.total, stored.total),
            ("row_count", export.row_count, stored.row_count),
            ("fingerprint", export.fingerprint, stored.fingerprint),
            ("source_sql", export.source_sql, stored.source_sql),
        ):
            if expected != actual:
                raise ProvenanceMismatchError(
                    f"{label} mismatch for {export.issue_code} v{export.version}: "
                    f"export={expected!r} database={actual!r}"
                )

        _verify_source_rows(ledger, stored, export)
        _verify_view_definition(ledger, export.source_sql)

        recomputed = issue_fingerprint(
            stored.database_name,
            stored.issue_code,
            stored.version,
            stored.source_rows,
        )
        if recomputed != stored.fingerprint:
            raise ProvenanceMismatchError(
                "stored fingerprint does not match the recomputed source-row hash"
            )
        return {
            "ok": True,
            "database_name": ledger.database_name,
            "database_path": db_path,
            "issue_code": export.issue_code,
            "version": export.version,
            "total": stored.total,
            "row_count": stored.row_count,
            "fingerprint": stored.fingerprint,
            "source_rows": [row.as_dict() for row in stored.source_rows],
        }
    finally:
        ledger.close()


def _verify_source_rows(
    ledger: LedgerDatabase, stored: ExportIssue, export: ExportIssue
) -> None:
    if len(export.source_rows) != len(stored.source_rows):
        raise ProvenanceMismatchError("source row count differs from the database")
    for expected in export.source_rows:
        row = ledger.connection.execute(
            "SELECT rowid, entry_id, booked_at, status, amount "
            "FROM ledger_entries WHERE rowid = ?",
            (expected.rowid,),
        ).fetchone()
        if row is None:
            raise ProvenanceMismatchError(
                f"ledger rowid {expected.rowid} no longer exists"
            )
        actual = _source_row(row)
        if actual != expected:
            raise ProvenanceMismatchError(
                f"ledger rowid {expected.rowid} changed: "
                f"export={expected!r} database={actual!r}"
            )


def _verify_view_definition(ledger: LedgerDatabase, expected_sql: str) -> None:
    row = ledger.connection.execute(
        "SELECT sql FROM sqlite_schema WHERE type = 'view' AND name = ?",
        (VIEW_NAME,),
    ).fetchone()
    if row is None:
        raise ProvenanceMismatchError("database has no 'daily' view")
    if str(row["sql"]) != expected_sql:
        raise ProvenanceMismatchError(
            "daily view definition differs from the exported source SQL"
        )


def attach_database(
    main_path: os.PathLike[str] | str,
    attached_path: os.PathLike[str] | str,
    schema_name: str = "peer",
) -> Tuple[sqlite3.Connection, AttachedDatabase]:
    """Open ``main_path`` and attach a second database under ``schema_name``."""

    if not schema_name.isidentifier():
        raise ValueError("schema_name must be a valid SQL identifier")
    connection = sqlite3.connect(os.path.abspath(os.fspath(main_path)))
    connection.row_factory = sqlite3.Row
    connection.execute(
        "ATTACH DATABASE ? AS " + schema_name,
        (os.path.abspath(os.fspath(attached_path)),),
    )
    return connection, _attached_info(connection, schema_name)


def list_databases(connection: sqlite3.Connection) -> List[AttachedDatabase]:
    """List every attached schema and whether it carries a ``daily`` object."""

    schemas = [
        str(row[1]) for row in connection.execute("PRAGMA database_list").fetchall()
    ]
    return [_attached_info(connection, schema) for schema in schemas]


def _attached_info(
    connection: sqlite3.Connection, schema_name: str
) -> AttachedDatabase:
    file_path = ""
    for row in connection.execute("PRAGMA database_list").fetchall():
        if str(row[1]) == schema_name:
            file_path = str(row[2])
            break
    obj = connection.execute(
        "SELECT type, sql FROM " + schema_name + ".sqlite_schema WHERE name = ?",
        (VIEW_NAME,),
    ).fetchone()
    return AttachedDatabase(
        schema_name=schema_name,
        file_path=file_path,
        has_daily=obj is not None,
        daily_sql=None if obj is None else str(obj[1]),
        daily_type=None if obj is None else str(obj[0]),
    )


def list_daily_objects(connection: sqlite3.Connection) -> List[AttachedDatabase]:
    """Return all schemas (main plus attached) that define a ``daily`` object."""

    return [info for info in list_databases(connection) if info.has_daily]


def effective_daily_database(connection: sqlite3.Connection) -> AttachedDatabase:
    """Identify which schema actually answers an unqualified ``daily`` query.

    SQLite resolves an unqualified view name against ``main`` first and only
    then against attached schemas, so equal-named objects must be disambiguated
    explicitly.  The returned object records the winning schema, its file and
    the exact view SQL that will run.
    """

    candidates = list_daily_objects(connection)
    if not candidates:
        raise ReconcileError("no schema defines a 'daily' object")
    for info in candidates:
        if info.schema_name == "main":
            return info
    return candidates[0]


def explain_daily(connection: sqlite3.Connection) -> dict:
    """Explain which ``daily`` object is effective across attached schemas."""

    objects = list_daily_objects(connection)
    effective = effective_daily_database(connection)
    return {
        "effective_schema": effective.schema_name,
        "effective_file": effective.file_path,
        "effective_sql": effective.daily_sql,
        "candidates": [
            {
                "schema_name": info.schema_name,
                "file_path": info.file_path,
                "daily_type": info.daily_type,
                "daily_sql": info.daily_sql,
            }
            for info in objects
        ],
    }


def _source_row(row: sqlite3.Row) -> SourceRow:
    return SourceRow(
        rowid=int(row["rowid"]),
        entry_id=str(row["entry_id"]),
        booked_at=str(row["booked_at"]),
        status=str(row["status"]),
        amount=int(row["amount"]),
    )
