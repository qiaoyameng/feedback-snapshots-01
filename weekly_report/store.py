###############################################################################
#
# Weekly report store: a SQLite backed, versioned, streaming report engine.
#
# SPDX-License-Identifier: BSD-2-Clause
#
###############################################################################

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import tempfile
import threading
import zipfile
from datetime import date, datetime, timezone
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from xlsxwriter import Workbook

from .model import (
    Action,
    DailyResult,
    DetailRecord,
    IngestResult,
    IngestStatus,
    NoPublicationError,
    Publication,
    PublicationInterrupted,
    PublicationNotFoundError,
    ResultStatus,
    SealedDay,
    StoreClosedError,
    Submission,
    ValidationError,
    WeeklyResult,
    WorkbookIntegrityError,
    classify,
    normalize_day,
    normalize_week,
    week_bounds,
    _as_date,
)


SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    seq            INTEGER PRIMARY KEY AUTOINCREMENT,
    identity       TEXT    NOT NULL,
    document_id    TEXT    NOT NULL,
    ticket_no      TEXT    NOT NULL,
    valid_from     TEXT    NOT NULL,
    valid_to       TEXT    NOT NULL,
    service_date   TEXT    NOT NULL,
    day            TEXT    NOT NULL,
    week           TEXT    NOT NULL,
    revision       INTEGER NOT NULL,
    action         TEXT    NOT NULL,
    approved       INTEGER NOT NULL,
    numerator      INTEGER NOT NULL,
    denominator    INTEGER NOT NULL,
    received_at    TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS events_identity_seq ON events (identity, seq);
CREATE INDEX IF NOT EXISTS events_day_seq ON events (day, seq);
CREATE INDEX IF NOT EXISTS events_week_seq ON events (week, seq);

CREATE TABLE IF NOT EXISTS identities (
    identity             TEXT    PRIMARY KEY,
    revision             INTEGER NOT NULL,
    state                TEXT    NOT NULL,
    day                  TEXT    NOT NULL,
    week                 TEXT    NOT NULL,
    numerator            INTEGER NOT NULL,
    denominator          INTEGER NOT NULL,
    last_submit_numerator   INTEGER NOT NULL,
    last_submit_denominator INTEGER NOT NULL,
    seq                  INTEGER NOT NULL,
    document_id          TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS identities_day ON identities (day, seq);
CREATE INDEX IF NOT EXISTS identities_week ON identities (week, seq);

CREATE TABLE IF NOT EXISTS sealed_days (
    day            TEXT    PRIMARY KEY,
    week           TEXT    NOT NULL,
    ledger_seq     INTEGER NOT NULL,
    status         TEXT    NOT NULL,
    numerator      INTEGER NOT NULL,
    denominator    INTEGER NOT NULL,
    detail_count   INTEGER NOT NULL,
    sealed_at      TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS sealed_days_week ON sealed_days (week);

CREATE TABLE IF NOT EXISTS sealed_details (
    day            TEXT    NOT NULL,
    seq            INTEGER NOT NULL,
    identity       TEXT    NOT NULL,
    document_id    TEXT    NOT NULL,
    ticket_no      TEXT    NOT NULL,
    valid_from     TEXT    NOT NULL,
    valid_to       TEXT    NOT NULL,
    service_date   TEXT    NOT NULL,
    revision       INTEGER NOT NULL,
    action         TEXT    NOT NULL,
    numerator      INTEGER NOT NULL,
    denominator    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS sealed_details_day ON sealed_details (day, seq);

CREATE TABLE IF NOT EXISTS paused_events (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    identity       TEXT    NOT NULL,
    document_id    TEXT    NOT NULL,
    ticket_no      TEXT    NOT NULL,
    valid_from     TEXT    NOT NULL,
    valid_to       TEXT    NOT NULL,
    service_date   TEXT    NOT NULL,
    day            TEXT    NOT NULL,
    week           TEXT    NOT NULL,
    revision       INTEGER NOT NULL,
    action         TEXT    NOT NULL,
    approved       INTEGER NOT NULL,
    numerator      INTEGER NOT NULL,
    denominator    INTEGER NOT NULL,
    reason         TEXT    NOT NULL,
    received_at    TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS paused_events_day ON paused_events (day);

CREATE TABLE IF NOT EXISTS publications (
    version        INTEGER PRIMARY KEY AUTOINCREMENT,
    week           TEXT    NOT NULL,
    status         TEXT    NOT NULL,
    path           TEXT    NOT NULL DEFAULT '',
    sha256         TEXT    NOT NULL DEFAULT '',
    size_bytes     INTEGER NOT NULL DEFAULT 0,
    ledger_seq     INTEGER NOT NULL,
    created_at     TEXT    NOT NULL,
    ready_at       TEXT
);
CREATE INDEX IF NOT EXISTS publications_week_status
    ON publications (week, status, version);

CREATE TABLE IF NOT EXISTS pub_daily (
    version        INTEGER NOT NULL,
    day            TEXT    NOT NULL,
    week           TEXT    NOT NULL,
    status         TEXT    NOT NULL,
    numerator      INTEGER NOT NULL,
    denominator    INTEGER NOT NULL,
    detail_count   INTEGER NOT NULL,
    sealed         INTEGER NOT NULL,
    sealed_version INTEGER,
    PRIMARY KEY (version, day)
);

CREATE TABLE IF NOT EXISTS pub_weekly (
    version        INTEGER PRIMARY KEY,
    week           TEXT    NOT NULL,
    status         TEXT    NOT NULL,
    numerator      INTEGER NOT NULL,
    denominator    INTEGER NOT NULL,
    detail_count   INTEGER NOT NULL,
    sealed_day_count INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS pub_details (
    version        INTEGER NOT NULL,
    seq            INTEGER NOT NULL,
    day            TEXT    NOT NULL,
    week           TEXT    NOT NULL,
    document_id    TEXT    NOT NULL,
    ticket_no      TEXT    NOT NULL,
    valid_from     TEXT    NOT NULL,
    valid_to       TEXT    NOT NULL,
    revision       INTEGER NOT NULL,
    action         TEXT    NOT NULL,
    numerator      INTEGER NOT NULL,
    denominator    INTEGER NOT NULL,
    PRIMARY KEY (version, seq)
);
CREATE INDEX IF NOT EXISTS pub_details_day ON pub_details (version, day);
"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _identity(submission: Submission) -> str:
    # A qualification identity is the ticket plus its validity period.  A
    # ticket number on its own isn't unique: a reissued ticket can carry the
    # same number over a different validity period, and those two must be
    # counted separately.  The service date is deliberately *not* part of the
    # identity so that a resend which only corrects the service date updates
    # one qualification instead of creating a second one.
    return "\x1f".join(
        (
            submission.ticket_no,
            submission.valid_from.isoformat(),
            submission.valid_to.isoformat(),
        )
    )


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


class WeeklyReportStore:
    """A versioned weekly qualification report store.

    All writes and reads go through SQLite on disk.  The in-process memory
    footprint is bounded by the SQLite page cache, a small ingest batch, and
    the single row that ``xlsxwriter`` keeps in ``constant_memory`` mode.
    Historical detail and sealed-day bodies therefore aren't held in Python
    memory.

    Publication is versioned per workbook:

    * A version is built from one ledger high-water mark (``ledger_seq``).
    * Daily rows, the weekly row, detail rows, and the workbook are all
      materialized from, and written from, that same snapshot.
    * The previous ready version's file is never opened for writing.  New
      versions use a new filename and are atomically renamed into place.
    * A ``building`` version is invisible to readers, so an interrupted
      publication can't pair a new daily table with an old weekly summary.
    """

    def __init__(
        self,
        path: str,
        *,
        batch_size: int = 2000,
        sqlite_cache_kib: int = 8192,
        publication_dir: Optional[str] = None,
    ) -> None:
        if not path:
            raise ValidationError("Store path is required")
        self.path = os.path.abspath(path)
        self.root = os.path.dirname(self.path)
        self.publication_dir = publication_dir or os.path.join(
            self.root, "publications"
        )
        self.batch_size = max(1, int(batch_size))
        self._lock = threading.RLock()
        self._closed = False

        os.makedirs(self.root, exist_ok=True)
        os.makedirs(self.publication_dir, exist_ok=True)

        self._conn = sqlite3.connect(
            self.path, timeout=30, isolation_level=None, check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        self._configure_sqlite(sqlite_cache_kib)
        self._conn.executescript(SCHEMA)
        self._recover_interrupted_publications()

    def _configure_sqlite(self, cache_kib: int) -> None:
        # Keep SQLite's own page cache bounded.  A negative cache_size is KiB.
        self._conn.execute(f"PRAGMA cache_size = -{int(cache_kib)}")
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA synchronous = NORMAL")
        self._conn.execute("PRAGMA temp_store = FILE")
        self._conn.execute("PRAGMA mmap_size = 0")
        self._conn.execute("PRAGMA foreign_keys = ON")

    # ------------------------------------------------------------------
    # Context manager and lifecycle.
    # ------------------------------------------------------------------
    def __enter__(self) -> "WeeklyReportStore":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._conn.close()
            self._closed = True

    def _connection(self) -> sqlite3.Connection:
        if self._closed:
            raise StoreClosedError("The weekly report store is closed")
        return self._conn

    # ------------------------------------------------------------------
    # Ingest.
    # ------------------------------------------------------------------
    def ingest(self, submission: Any) -> IngestResult:
        """Accept one incoming qualification record.

        Older resends and unapproved revocations/restores don't change the
        ledger.  Records for a formally sealed day are paused and kept in
        ``paused_events`` for later handling; the sealed day's result stays
        readable.
        """

        return self.ingest_many([submission])["last_result"]

    def ingest_many(self, submissions: Iterable[Any]) -> Dict[str, Any]:
        """Ingest many submissions without retaining them in memory.

        The input is consumed one record at a time.  Rows are written in
        batches inside a single transaction.  Only aggregate counters are
        kept, so the caller can stream hundreds of thousands of corrections.
        """

        counts = {
            IngestStatus.ACCEPTED.value: 0,
            IngestStatus.IGNORED_OLDER.value: 0,
            IngestStatus.IGNORED_UNAPPROVED.value: 0,
            IngestStatus.PAUSED.value: 0,
        }
        last_result: Optional[IngestResult] = None
        pending: List[Tuple[Any, ...]] = []

        with self._lock:
            conn = self._connection()
            conn.execute("BEGIN IMMEDIATE")
            try:
                for raw in submissions:
                    result, row = self._prepare_ingest(raw)
                    counts[result.status.value] += 1
                    last_result = result
                    if row is not None:
                        pending.append(row)
                    if len(pending) >= self.batch_size:
                        self._flush_pending(pending)
                        pending.clear()
                if pending:
                    self._flush_pending(pending)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

        counts["last_result"] = last_result
        return counts

    def _prepare_ingest(self, raw: Any) -> Tuple[IngestResult, Optional[Tuple[Any, ...]]]:
        # Validate before touching the sealed/latest state so malformed input
        # is rejected loudly instead of being silently paused.
        if isinstance(raw, Submission):
            submission = raw.normalize()
        else:
            submission = Submission.from_mapping(raw).normalize()

        conn = self._connection()
        day = submission.service_date
        week = normalize_week(day)

        sealed = conn.execute(
            "SELECT 1 FROM sealed_days WHERE day = ?", (day.isoformat(),)
        ).fetchone()
        if sealed is not None:
            row = self._event_row(submission, pause_reason="sealed_day")
            return (
                IngestResult(
                    IngestStatus.PAUSED,
                    "service day is sealed; submission is paused",
                    submission.revision,
                ),
                row,
            )

        if submission.action in (Action.REVOKE, Action.RESTORE) and not submission.approved:
            return (
                IngestResult(
                    IngestStatus.IGNORED_UNAPPROVED,
                    f"unapproved {submission.action.value} doesn't affect the ledger",
                    submission.revision,
                ),
                None,
            )

        identity = _identity(submission)
        current = conn.execute(
            "SELECT revision FROM identities WHERE identity = ?", (identity,)
        ).fetchone()
        if current is not None and submission.revision <= current["revision"]:
            return (
                IngestResult(
                    IngestStatus.IGNORED_OLDER,
                    f"revision {submission.revision} isn't newer than "
                    f"accepted revision {current['revision']}",
                    submission.revision,
                ),
                None,
            )

        return (
            IngestResult(
                IngestStatus.ACCEPTED,
                f"{submission.action.value} accepted",
                submission.revision,
            ),
            self._event_row(submission),
        )

    @staticmethod
    def _event_row(submission: Submission, pause_reason: str = "") -> Tuple[Any, ...]:
        return (
            _identity(submission),
            submission.document_id,
            submission.ticket_no,
            submission.valid_from.isoformat(),
            submission.valid_to.isoformat(),
            submission.service_date.isoformat(),
            submission.service_date.isoformat(),
            normalize_week(submission.service_date),
            submission.revision,
            submission.action.value,
            1 if submission.approved else 0,
            submission.numerator,
            submission.denominator,
            _utc_now(),
            pause_reason,
        )

    def _flush_pending(self, rows: Sequence[Tuple[Any, ...]]) -> None:
        # Each row is either a ledger event (15 fields, empty pause reason) or
        # a paused event (same 15 fields with a reason).
        conn = self._connection()
        for row in rows:
            if row[-1]:
                conn.execute(
                    """
                    INSERT INTO paused_events (
                        identity, document_id, ticket_no, valid_from, valid_to,
                        service_date, day, week, revision, action, approved,
                        numerator, denominator, received_at, reason
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    row,
                )
                continue

            self._append_event(conn, row[:-1])

    def _append_event(self, conn: sqlite3.Connection, row: Tuple[Any, ...]) -> None:
        (
            identity,
            document_id,
            ticket_no,
            valid_from,
            valid_to,
            service_date,
            day,
            week,
            revision,
            action,
            approved,
            numerator,
            denominator,
            received_at,
        ) = row

        # A restore can carry its own values; if it doesn't, reuse the last
        # submitted values for the same identity.
        current = conn.execute(
            """
            SELECT last_submit_numerator, last_submit_denominator
            FROM identities WHERE identity = ?
            """,
            (identity,),
        ).fetchone()

        effective_numerator = numerator
        effective_denominator = denominator
        last_submit_numerator = numerator
        last_submit_denominator = denominator

        if current is not None:
            last_submit_numerator = current["last_submit_numerator"]
            last_submit_denominator = current["last_submit_denominator"]

        if action == Action.REVOKE.value:
            effective_numerator = 0
            effective_denominator = 0
            state = "revoked"
        elif action == Action.RESTORE.value:
            if numerator == 0 and denominator == 0 and current is not None:
                effective_numerator = last_submit_numerator
                effective_denominator = last_submit_denominator
            last_submit_numerator = effective_numerator
            last_submit_denominator = effective_denominator
            state = "active"
        else:
            state = "active"
            last_submit_numerator = numerator
            last_submit_denominator = denominator

        conn.execute(
            """
            INSERT INTO events (
                identity, document_id, ticket_no, valid_from, valid_to,
                service_date, day, week, revision, action, approved,
                numerator, denominator, received_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                identity,
                document_id,
                ticket_no,
                valid_from,
                valid_to,
                service_date,
                day,
                week,
                revision,
                action,
                approved,
                effective_numerator,
                effective_denominator,
                received_at,
            ),
        )
        seq = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])

        conn.execute(
            """
            INSERT INTO identities (
                identity, revision, state, day, week, numerator, denominator,
                last_submit_numerator, last_submit_denominator, seq, document_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (identity) DO UPDATE SET
                revision = excluded.revision,
                state = excluded.state,
                day = excluded.day,
                week = excluded.week,
                numerator = excluded.numerator,
                denominator = excluded.denominator,
                last_submit_numerator = excluded.last_submit_numerator,
                last_submit_denominator = excluded.last_submit_denominator,
                seq = excluded.seq,
                document_id = excluded.document_id
            """,
            (
                identity,
                revision,
                state,
                day,
                week,
                effective_numerator,
                effective_denominator,
                last_submit_numerator,
                last_submit_denominator,
                seq,
                document_id,
            ),
        )

    # ------------------------------------------------------------------
    # Snapshot helpers.
    # ------------------------------------------------------------------
    def _ledger_seq(self, conn: Optional[sqlite3.Connection] = None) -> int:
        conn = conn or self._connection()
        row = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()
        return int(row[0])

    def _sealed_row(self, day: date) -> Optional[sqlite3.Row]:
        return self._connection().execute(
            "SELECT * FROM sealed_days WHERE day = ?", (day.isoformat(),)
        ).fetchone()

    def _live_daily_values(
        self, day: date, week: str, ledger_seq: int
    ) -> Tuple[int, int, int]:
        # Aggregate the point-in-time event snapshot in SQLite.  Using the
        # same window function as the detail writer guarantees that the
        # summary and the detail table make the same inclusion decisions for
        # a given ledger high-water mark.  Only one aggregate row is
        # materialized in Python.
        conn = self._connection()
        row = conn.execute(
            """
            SELECT
                COALESCE(SUM(e.numerator), 0)   AS numerator,
                COALESCE(SUM(e.denominator), 0) AS denominator,
                COUNT(*)                        AS detail_count
            FROM (
                SELECT
                    e.*,
                    ROW_NUMBER() OVER (
                        PARTITION BY e.identity ORDER BY e.seq DESC
                    ) AS rn
                FROM events e
                WHERE e.seq <= ?
            ) e
            WHERE e.rn = 1 AND e.day = ? AND e.action != 'revoke'
            """,
            (ledger_seq, day.isoformat()),
        ).fetchone()
        return int(row["numerator"]), int(row["denominator"]), int(row["detail_count"])

    def _sealed_row(self, day: date) -> Optional[sqlite3.Row]:
        return self._connection().execute(
            "SELECT * FROM sealed_days WHERE day = ?", (day.isoformat(),)
        ).fetchone()

    def _default_version(self, week: str) -> Optional[int]:
        conn = self._connection()
        latest = conn.execute(
            """
            SELECT version, ledger_seq FROM publications
            WHERE week = ? AND status = 'ready'
            ORDER BY version DESC LIMIT 1
            """,
            (week,),
        ).fetchone()
        if latest is None:
            return None

        current_seq = self._ledger_seq(conn)
        seal = conn.execute(
            "SELECT MAX(ledger_seq) FROM sealed_days WHERE week = ?", (week,)
        ).fetchone()
        max_seal_seq = int(seal[0] or 0)

        # Only a publication that includes every accepted event is a
        # "current" readable version.  If corrections arrived after the last
        # publication, or a day in the week was sealed after it, returning
        # that publication would show a stale summary next to a fresher daily
        # or sealed value.  In that case the coherent view is the live
        # snapshot, whose daily and weekly values are still computed together.
        if int(latest["ledger_seq"]) != current_seq:
            return None
        if max_seal_seq and int(latest["ledger_seq"]) < max_seal_seq:
            return None
        return int(latest["version"])

    # ------------------------------------------------------------------
    # Sealing.
    # ------------------------------------------------------------------
    def seal_day(self, value: Any) -> SealedDay:
        """Freeze a day's values on disk.

        If a ready publication covers the day, the seal freezes exactly the
        publication's versioned values and detail rows.  That keeps the
        sealed day, its weekly summary, the saved values and the workbook on
        the same version.  Corrections that arrived after the newest ready
        publication are published before the seal, so the seal never needs a
        separate live snapshot.

        The sealed body is written into ``sealed_details`` with ``INSERT ...
        SELECT``.  Only aggregate metadata is kept in Python, so adding sealed
        days never accumulates historical detail bodies in memory.
        """

        day = normalize_day(value)
        week = normalize_week(day)

        with self._lock:
            conn = self._connection()
            existing = self._sealed_row(day)
            if existing is not None:
                return self._sealed_day_from_row(existing)

            # A seal freezes one coherent publication.  If corrections arrived
            # after the newest ready publication, publish first so the seal,
            # the weekly summary and the workbook all quote the same version
            # instead of falling back to a separate live snapshot.
            current_seq = self._ledger_seq(conn)
            latest = conn.execute(
                """
                SELECT version, ledger_seq FROM publications
                WHERE week = ? AND status = 'ready'
                ORDER BY version DESC LIMIT 1
                """,
                (week,),
            ).fetchone()
            if latest is not None and int(latest["ledger_seq"]) != current_seq:
                self.publish(week)
            elif latest is None:
                self.publish(week)

            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = self._sealed_row(day)
                if existing is not None:
                    conn.execute("COMMIT")
                    return self._sealed_day_from_row(existing)

                publication = conn.execute(
                    """
                    SELECT version, ledger_seq FROM publications
                    WHERE week = ? AND status = 'ready'
                    ORDER BY version DESC LIMIT 1
                    """,
                    (week,),
                ).fetchone()

                if publication is not None:
                    daily = conn.execute(
                        """
                        SELECT status, numerator, denominator, detail_count
                        FROM pub_daily
                        WHERE version = ? AND day = ?
                        """,
                        (int(publication["version"]), day.isoformat()),
                    ).fetchone()
                else:
                    daily = None

                if daily is not None:
                    status = daily["status"]
                    numerator = int(daily["numerator"])
                    denominator = int(daily["denominator"])
                    detail_count = int(daily["detail_count"])
                    source_version = int(publication["version"])
                else:
                    ledger_seq = self._ledger_seq(conn)
                    numerator, denominator, detail_count = self._live_daily_values(
                        day, week, ledger_seq
                    )
                    status = classify(numerator, denominator, detail_count).value
                    source_version = None

                conn.execute(
                    """
                    INSERT INTO sealed_days (
                        day, week, ledger_seq, status, numerator, denominator,
                        detail_count, sealed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        day.isoformat(),
                        week,
                        self._ledger_seq(conn),
                        status,
                        numerator,
                        denominator,
                        detail_count,
                        _utc_now(),
                    ),
                )

                # Freeze the body on disk.  No Python-side row list is built.
                if source_version is not None:
                    conn.execute(
                        """
                        INSERT INTO sealed_details (
                            day, seq, identity, document_id, ticket_no,
                            valid_from, valid_to, service_date, revision,
                            action, numerator, denominator
                        )
                        SELECT
                            day, seq,
                            document_id || char(31) || ticket_no || char(31) ||
                                valid_from || char(31) || valid_to,
                            document_id, ticket_no, valid_from, valid_to, day,
                            revision, action, numerator, denominator
                        FROM pub_details
                        WHERE version = ? AND day = ?
                        """,
                        (source_version, day.isoformat()),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO sealed_details (
                            day, seq, identity, document_id, ticket_no,
                            valid_from, valid_to, service_date, revision,
                            action, numerator, denominator
                        )
                        SELECT
                            e.day, e.seq, e.identity, e.document_id,
                            e.ticket_no, e.valid_from, e.valid_to,
                            e.service_date, e.revision, e.action,
                            e.numerator, e.denominator
                        FROM (
                            SELECT
                                e.*,
                                ROW_NUMBER() OVER (
                                    PARTITION BY e.identity ORDER BY e.seq DESC
                                ) AS rn
                            FROM events e
                            WHERE e.seq <= ?
                        ) e
                        WHERE e.rn = 1 AND e.day = ? AND e.action != 'revoke'
                        """,
                        (self._ledger_seq(conn), day.isoformat()),
                    )

                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

            # Publish the sealed state immediately.  The new version carries
            # the seal flag and its frozen detail body, so the workbook, the
            # daily table, the weekly summary and the saved values all point
            # at the seal instead of an older pre-seal publication.
            self.publish(week)

            row = self._sealed_row(day)
            return self._sealed_day_from_row(row)

    def unseal_day(self, value: Any) -> None:
        """Remove a seal.  Intended for administrative corrections."""

        day = normalize_day(value)
        with self._lock:
            conn = self._connection()
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("DELETE FROM sealed_details WHERE day = ?", (day.isoformat(),))
                conn.execute("DELETE FROM sealed_days WHERE day = ?", (day.isoformat(),))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    @staticmethod
    def _sealed_day_from_row(row: sqlite3.Row) -> SealedDay:
        return SealedDay(
            day=_as_date(row["day"], "day"),
            week=row["week"],
            version=int(row["ledger_seq"]),
            status=ResultStatus(row["status"]),
            numerator=int(row["numerator"]),
            denominator=int(row["denominator"]),
            detail_count=int(row["detail_count"]),
            sealed_at=row["sealed_at"],
        )

    def sealed_days(self, week: Optional[Any] = None) -> List[SealedDay]:
        conn = self._connection()
        if week is not None:
            normalized = normalize_week(week)
            rows = conn.execute(
                "SELECT * FROM sealed_days WHERE week = ? ORDER BY day", (normalized,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM sealed_days ORDER BY day").fetchall()
        return [self._sealed_day_from_row(row) for row in rows]

    def paused_count(self, day: Optional[Any] = None) -> int:
        conn = self._connection()
        if day is None:
            row = conn.execute("SELECT COUNT(*) FROM paused_events").fetchone()
        else:
            normalized = normalize_day(day)
            row = conn.execute(
                "SELECT COUNT(*) FROM paused_events WHERE day = ?",
                (normalized.isoformat(),),
            ).fetchone()
        return int(row[0])

    # ------------------------------------------------------------------
    # Publication.
    # ------------------------------------------------------------------
    def publish(self, week: Any, fail_after: Optional[str] = None) -> Publication:
        """Publish an immutable workbook version for a week.

        ``fail_after`` is a test/operations hook.  It can be one of
        ``snapshot``, ``workbook`` or ``before_ready``.  At each point the
        previous ready publication is left untouched and readable.
        """

        normalized_week = normalize_week(week)
        with self._lock:
            conn = self._connection()
            conn.execute("BEGIN IMMEDIATE")
            try:
                ledger_seq = self._ledger_seq(conn)
                created_at = _utc_now()
                cursor = conn.execute(
                    """
                    INSERT INTO publications (week, status, ledger_seq, created_at)
                    VALUES (?, 'building', ?, ?)
                    """,
                    (normalized_week, ledger_seq, created_at),
                )
                version = int(cursor.lastrowid)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

            final_path = self._publication_path(normalized_week, version)
            temp_path = final_path + ".tmp"
            try:
                self._materialize_publication(conn, version, normalized_week, ledger_seq)
                if fail_after == "snapshot":
                    raise PublicationInterrupted("publication interrupted after snapshot")

                self._write_publication_workbook(
                    temp_path, version, normalized_week
                )
                if fail_after == "workbook":
                    raise PublicationInterrupted("publication interrupted after workbook")

                os.replace(temp_path, final_path)
                sha256 = _sha256_file(final_path)
                size_bytes = os.path.getsize(final_path)
                if fail_after == "before_ready":
                    self._discard_publication_files(version, final_path)
                    raise PublicationInterrupted(
                        "publication interrupted before it became ready"
                    )

                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        """
                        UPDATE publications
                        SET status = 'ready', path = ?, sha256 = ?, size_bytes = ?,
                            ready_at = ?
                        WHERE version = ? AND status = 'building'
                        """,
                        (final_path, sha256, size_bytes, _utc_now(), version),
                    )
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
            except BaseException:
                self._discard_publication_files(version, final_path)
                raise

            row = conn.execute(
                "SELECT * FROM publications WHERE version = ?", (version,)
            ).fetchone()
            return self._publication_from_row(row)

    def _publication_path(self, week: str, version: int) -> str:
        return os.path.join(
            self.publication_dir, f"week-{week}-v{version}.xlsx"
        )

    def _materialize_publication(
        self,
        conn: sqlite3.Connection,
        version: int,
        week: str,
        ledger_seq: int,
    ) -> None:
        # Everything below is inserted in one transaction and is derived from
        # the single ledger_seq captured above.  Building all three tables
        # before writing the workbook is what keeps the daily, weekly and
        # detail views on the same version even if the process is interrupted.
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DELETE FROM pub_daily WHERE version = ?", (version,))
            conn.execute("DELETE FROM pub_weekly WHERE version = ?", (version,))
            conn.execute("DELETE FROM pub_details WHERE version = ?", (version,))

            start, end = week_bounds(week)
            days = [date.fromordinal(start.toordinal() + i) for i in range(7)]

            sealed = {
                row["day"]: row
                for row in conn.execute(
                    "SELECT * FROM sealed_days WHERE week = ?", (week,)
                ).fetchall()
            }

            day_values: List[Tuple[date, int, int, int, Optional[sqlite3.Row]]] = []
            for day in days:
                if day.isoformat() in sealed:
                    row = sealed[day.isoformat()]
                    day_values.append(
                        (
                            day,
                            int(row["numerator"]),
                            int(row["denominator"]),
                            int(row["detail_count"]),
                            row,
                        )
                    )
                else:
                    numerator, denominator, detail_count = self._live_daily_values(
                        day, week, ledger_seq
                    )
                    day_values.append((day, numerator, denominator, detail_count, None))

            for day, numerator, denominator, detail_count, sealed_row in day_values:
                status = classify(numerator, denominator, detail_count)
                conn.execute(
                    """
                    INSERT INTO pub_daily (
                        version, day, week, status, numerator, denominator,
                        detail_count, sealed, sealed_version
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        version,
                        day.isoformat(),
                        week,
                        status.value,
                        numerator,
                        denominator,
                        detail_count,
                        1 if sealed_row is not None else 0,
                        version if sealed_row is not None else None,
                    ),
                )

            total_numerator = sum(item[1] for item in day_values)
            total_denominator = sum(item[2] for item in day_values)
            total_detail_count = sum(item[3] for item in day_values)
            sealed_count = sum(1 for item in day_values if item[4] is not None)
            weekly_status = classify(total_numerator, total_denominator, total_detail_count)

            conn.execute(
                """
                INSERT INTO pub_weekly (
                    version, week, status, numerator, denominator, detail_count,
                    sealed_day_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    version,
                    week,
                    weekly_status.value,
                    total_numerator,
                    total_denominator,
                    total_detail_count,
                    sealed_count,
                ),
            )

            # Detail rows for live days come from the same snapshot.  Sealed
            # days are copied from the sealed body, not re-derived from live
            # data, so a later version still shows exactly what was sealed.
            conn.execute(
                """
                INSERT INTO pub_details (
                    version, seq, day, week, document_id, ticket_no, valid_from,
                    valid_to, revision, action, numerator, denominator
                )
                SELECT
                    ?, e.seq, e.day, e.week, e.document_id, e.ticket_no,
                    e.valid_from, e.valid_to, e.revision, e.action,
                    e.numerator, e.denominator
                FROM (
                    SELECT
                        e.*,
                        ROW_NUMBER() OVER (
                            PARTITION BY e.identity ORDER BY e.seq DESC
                        ) AS rn
                    FROM events e
                    WHERE e.seq <= ?
                ) e
                WHERE e.rn = 1 AND e.week = ? AND e.action != 'revoke'
                """,
                (version, ledger_seq, week),
            )

            for day in sealed:
                conn.execute(
                    "DELETE FROM pub_details WHERE version = ? AND day = ?",
                    (version, day),
                )
                conn.execute(
                    """
                    INSERT INTO pub_details (
                        version, seq, day, week, document_id, ticket_no,
                        valid_from, valid_to, revision, action, numerator,
                        denominator
                    )
                    SELECT
                        ?, d.seq, d.day, ?, d.document_id, d.ticket_no,
                        d.valid_from, d.valid_to, d.revision, d.action,
                        d.numerator, d.denominator
                    FROM sealed_details d
                    WHERE d.day = ?
                    """,
                    (version, week, day),
                )

            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    def _write_publication_workbook(
        self, path: str, version: int, week: str
    ) -> None:
        conn = self._connection()
        workbook_tmpdir = tempfile.mkdtemp(prefix="weekly-xlsx-", dir=self.root)
        try:
            workbook = Workbook(path, {"constant_memory": True, "tmpdir": workbook_tmpdir})
            bold = workbook.add_format({"bold": True})

            daily = workbook.add_worksheet("Daily")
            daily.write_row(0, 0, ["Version", "Day", "Week", "Status", "Numerator", "Denominator", "Ratio", "DetailCount", "Sealed"], bold)
            daily.set_column(0, 0, 10)
            daily.set_column(1, 1, 14)
            daily.set_column(2, 2, 12)
            daily.set_column(3, 3, 18)
            daily.set_column(4, 8, 14)

            row_index = 1
            cursor = conn.execute(
                """
                SELECT version, day, week, status, numerator, denominator,
                       detail_count, sealed
                FROM pub_daily WHERE version = ? ORDER BY day
                """,
                (version,),
            )
            while True:
                rows = cursor.fetchmany(self.batch_size)
                if not rows:
                    break
                for row in rows:
                    ratio = self._ratio_for_status(
                        row["status"], row["numerator"], row["denominator"]
                    )
                    daily.write(row_index, 0, int(row["version"]))
                    daily.write(row_index, 1, row["day"])
                    daily.write(row_index, 2, row["week"])
                    daily.write(row_index, 3, row["status"])
                    daily.write(row_index, 4, int(row["numerator"]))
                    daily.write(row_index, 5, int(row["denominator"]))
                    if ratio is None:
                        daily.write_blank(row_index, 6, None)
                    else:
                        daily.write(row_index, 6, ratio)
                    daily.write(row_index, 7, int(row["detail_count"]))
                    daily.write(row_index, 8, "yes" if row["sealed"] else "no")
                    row_index += 1

            weekly = workbook.add_worksheet("Weekly")
            weekly.write_row(0, 0, ["Version", "Week", "Status", "Numerator", "Denominator", "Ratio", "DetailCount", "SealedDays"], bold)
            weekly.set_column(0, 0, 10)
            weekly.set_column(1, 1, 12)
            weekly.set_column(2, 2, 18)
            weekly.set_column(3, 7, 14)
            row = conn.execute(
                """
                SELECT version, week, status, numerator, denominator,
                       detail_count, sealed_day_count
                FROM pub_weekly WHERE version = ?
                """,
                (version,),
            ).fetchone()
            if row is not None:
                ratio = self._ratio_for_status(
                    row["status"], row["numerator"], row["denominator"]
                )
                weekly.write(1, 0, int(row["version"]))
                weekly.write(1, 1, row["week"])
                weekly.write(1, 2, row["status"])
                weekly.write(1, 3, int(row["numerator"]))
                weekly.write(1, 4, int(row["denominator"]))
                if ratio is None:
                    weekly.write_blank(1, 5, None)
                else:
                    weekly.write(1, 5, ratio)
                weekly.write(1, 6, int(row["detail_count"]))
                weekly.write(1, 7, int(row["sealed_day_count"]))

            details = workbook.add_worksheet("Details")
            details.write_row(0, 0, ["Version", "EventSeq", "Day", "Week", "DocumentId", "TicketNo", "ValidFrom", "ValidTo", "Revision", "Action", "Numerator", "Denominator"], bold)
            details.set_column(0, 0, 10)
            details.set_column(1, 1, 10)
            details.set_column(2, 3, 12)
            details.set_column(4, 4, 20)
            details.set_column(5, 5, 16)
            details.set_column(6, 7, 12)
            details.set_column(8, 8, 10)
            details.set_column(9, 9, 12)
            details.set_column(10, 11, 12)

            row_index = 1
            cursor = conn.execute(
                """
                SELECT version, seq, day, week, document_id, ticket_no,
                       valid_from, valid_to, revision, action, numerator,
                       denominator
                FROM pub_details WHERE version = ? ORDER BY day, seq
                """,
                (version,),
            )
            while True:
                rows = cursor.fetchmany(self.batch_size)
                if not rows:
                    break
                for row in rows:
                    details.write(row_index, 0, int(row["version"]))
                    details.write(row_index, 1, int(row["seq"]))
                    details.write(row_index, 2, row["day"])
                    details.write(row_index, 3, row["week"])
                    details.write(row_index, 4, row["document_id"])
                    details.write(row_index, 5, row["ticket_no"])
                    details.write(row_index, 6, row["valid_from"])
                    details.write(row_index, 7, row["valid_to"])
                    details.write(row_index, 8, int(row["revision"]))
                    details.write(row_index, 9, row["action"])
                    details.write(row_index, 10, int(row["numerator"]))
                    details.write(row_index, 11, int(row["denominator"]))
                    row_index += 1

            workbook.close()
        finally:
            shutil.rmtree(workbook_tmpdir, ignore_errors=True)

    @staticmethod
    def _ratio_for_status(status: str, numerator: int, denominator: int) -> Optional[float]:
        if status in (ResultStatus.NO_DATA.value, ResultStatus.NOT_COMPUTABLE.value):
            return None
        if denominator == 0:
            return None
        return numerator / denominator

    def _discard_publication_files(self, version: int, final_path: str) -> None:
        for path in (final_path, final_path + ".tmp"):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
        conn = self._connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM pub_daily WHERE version = ?", (version,))
            conn.execute("DELETE FROM pub_weekly WHERE version = ?", (version,))
            conn.execute("DELETE FROM pub_details WHERE version = ?", (version,))
            conn.execute(
                "UPDATE publications SET status = 'failed' WHERE version = ? AND status = 'building'",
                (version,),
            )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    def _recover_interrupted_publications(self) -> None:
        # A process that died mid-publication left a 'building' row.  Readers
        # already ignore it; clean up its parts and mark it failed so its
        # half-written body can never be mistaken for a publication.
        conn = self._connection()
        rows = conn.execute(
            "SELECT version, week, path FROM publications WHERE status = 'building'"
        ).fetchall()
        for row in rows:
            version = int(row["version"])
            final_path = row["path"] or self._publication_path(
                row["week"], version
            )
            self._discard_publication_files(version, final_path)

    @staticmethod
    def _publication_from_row(row: sqlite3.Row) -> Publication:
        return Publication(
            version=int(row["version"]),
            week=row["week"],
            status=row["status"],
            path=row["path"],
            sha256=row["sha256"],
            size_bytes=int(row["size_bytes"]),
            ledger_seq=int(row["ledger_seq"]),
            created_at=row["created_at"],
            ready_at=row["ready_at"],
        )

    def publication(self, version: int) -> Publication:
        conn = self._connection()
        row = conn.execute(
            "SELECT * FROM publications WHERE version = ?", (int(version),)
        ).fetchone()
        if row is None or row["status"] != "ready":
            raise PublicationNotFoundError(f"No ready publication version {version}")
        return self._publication_from_row(row)

    def latest_publication(self, week: Any) -> Publication:
        normalized = normalize_week(week)
        conn = self._connection()
        row = conn.execute(
            """
            SELECT * FROM publications
            WHERE week = ? AND status = 'ready'
            ORDER BY version DESC LIMIT 1
            """,
            (normalized,),
        ).fetchone()
        if row is None:
            raise NoPublicationError(f"No ready publication for week {normalized}")
        return self._publication_from_row(row)

    def publications(self, week: Optional[Any] = None) -> List[Publication]:
        conn = self._connection()
        if week is None:
            rows = conn.execute(
                "SELECT * FROM publications WHERE status = 'ready' ORDER BY version"
            ).fetchall()
        else:
            normalized = normalize_week(week)
            rows = conn.execute(
                """
                SELECT * FROM publications
                WHERE week = ? AND status = 'ready' ORDER BY version
                """,
                (normalized,),
            ).fetchall()
        return [self._publication_from_row(row) for row in rows]

    def open_workbook(self, version: int) -> str:
        """Verify and return the path to a ready workbook.

        Versions are immutable and stored under distinct filenames, so opening
        an older version while, or after, a newer version is built always
        yields the complete older file.
        """

        publication = self.publication(version)
        if not os.path.isfile(publication.path):
            raise WorkbookIntegrityError(
                f"Workbook for version {version} is missing: {publication.path}"
            )
        if _sha256_file(publication.path) != publication.sha256:
            raise WorkbookIntegrityError(
                f"Workbook for version {version} doesn't match its fingerprint"
            )
        if os.path.getsize(publication.path) != publication.size_bytes:
            raise WorkbookIntegrityError(
                f"Workbook for version {version} has an unexpected size"
            )
        try:
            with zipfile.ZipFile(publication.path, "r") as archive:
                if archive.testzip() is not None:
                    raise WorkbookIntegrityError(
                        f"Workbook for version {version} has a corrupt member"
                    )
        except zipfile.BadZipFile as exc:
            raise WorkbookIntegrityError(
                f"Workbook for version {version} isn't a valid xlsx file"
            ) from exc
        return publication.path

    # ------------------------------------------------------------------
    # Queries.
    # ------------------------------------------------------------------
    def query_day(self, value: Any, version: Optional[int] = None) -> DailyResult:
        """Return a day's aggregate.

        With no explicit version the result follows the default readable
        version for that week: the newest ready publication, or the live
        ledger if the publication predates a seal.  The returned
        ``DailyResult.version`` is the version all of its values belong to.
        """

        day = normalize_day(value)
        week = normalize_week(day)
        with self._lock:
            if version is None:
                selected = self._default_version(week)
                if selected is None:
                    return self._live_day_result(day, week)
                version = selected
            else:
                self._assert_version_week(int(version), week)

        conn = self._connection()
        row = conn.execute(
            "SELECT * FROM pub_daily WHERE version = ? AND day = ?",
            (int(version), day.isoformat()),
        ).fetchone()
        if row is None:
            raise ValidationError(
                f"Day {day.isoformat()} isn't in publication version {version}"
            )
        return self._daily_from_row(row)

    def query_week(self, value: Any, version: Optional[int] = None) -> WeeklyResult:
        """Return a week's aggregate and its seven daily rows."""

        week = normalize_week(value)
        with self._lock:
            if version is None:
                selected = self._default_version(week)
                if selected is None:
                    return self._live_week_result(week)
                version = selected
            else:
                self._assert_version_week(int(version), week)

        return self._published_week_result(int(version), week)

    def _assert_version_week(self, version: int, week: str) -> None:
        conn = self._connection()
        row = conn.execute(
            "SELECT week, status FROM publications WHERE version = ?", (version,)
        ).fetchone()
        if row is None or row["status"] != "ready":
            raise PublicationNotFoundError(f"No ready publication version {version}")
        if row["week"] != week:
            raise ValidationError(
                f"Publication version {version} belongs to week {row['week']}, "
                f"not {week}"
            )

    def _daily_from_row(self, row: sqlite3.Row) -> DailyResult:
        return DailyResult(
            version=int(row["version"]),
            day=_as_date(row["day"], "day"),
            week=row["week"],
            status=ResultStatus(row["status"]),
            numerator=int(row["numerator"]),
            denominator=int(row["denominator"]),
            detail_count=int(row["detail_count"]),
            sealed=bool(row["sealed"]),
            sealed_version=row["sealed_version"],
        )

    def _published_week_result(self, version: int, week: str) -> WeeklyResult:
        conn = self._connection()
        weekly = conn.execute(
            "SELECT * FROM pub_weekly WHERE version = ?", (version,)
        ).fetchone()
        if weekly is None:
            raise NoPublicationError(f"No weekly values for publication {version}")
        rows = conn.execute(
            "SELECT * FROM pub_daily WHERE version = ? ORDER BY day", (version,)
        ).fetchall()
        return WeeklyResult(
            version=version,
            week=week,
            status=ResultStatus(weekly["status"]),
            numerator=int(weekly["numerator"]),
            denominator=int(weekly["denominator"]),
            detail_count=int(weekly["detail_count"]),
            days=[self._daily_from_row(row) for row in rows],
            sealed_day_count=int(weekly["sealed_day_count"]),
        )

    def _live_day_result(self, day: date, week: str) -> DailyResult:
        conn = self._connection()
        sealed = self._sealed_row(day)
        if sealed is not None:
            status = ResultStatus(sealed["status"])
            numerator = int(sealed["numerator"])
            denominator = int(sealed["denominator"])
            detail_count = int(sealed["detail_count"])
            return DailyResult(
                version=0,
                day=day,
                week=week,
                status=status,
                numerator=numerator,
                denominator=denominator,
                detail_count=detail_count,
                sealed=True,
                sealed_version=int(sealed["ledger_seq"]),
            )

        ledger_seq = self._ledger_seq(conn)
        numerator, denominator, detail_count = self._live_daily_values(
            day, week, ledger_seq
        )
        return DailyResult(
            version=0,
            day=day,
            week=week,
            status=classify(numerator, denominator, detail_count),
            numerator=numerator,
            denominator=denominator,
            detail_count=detail_count,
            sealed=False,
        )

    def _live_week_result(self, week: str) -> WeeklyResult:
        start, end = week_bounds(week)
        daily: List[DailyResult] = []
        for offset in range(7):
            day = date.fromordinal(start.toordinal() + offset)
            daily.append(self._live_day_result(day, week))

        numerator = sum(item.numerator for item in daily)
        denominator = sum(item.denominator for item in daily)
        detail_count = sum(item.detail_count for item in daily)
        sealed_count = sum(1 for item in daily if item.sealed)
        return WeeklyResult(
            version=0,
            week=week,
            status=classify(numerator, denominator, detail_count),
            numerator=numerator,
            denominator=denominator,
            detail_count=detail_count,
            days=daily,
            sealed_day_count=sealed_count,
        )

    # ------------------------------------------------------------------
    # Values and details.
    # ------------------------------------------------------------------
    def read_values(self, version: int) -> Dict[str, Any]:
        """Read the values actually saved for a version.

        The daily, weekly and workbook values all come from the version's
        materialized rows.  The workbook path and fingerprint are included so
        callers can prove the file and the rows are the same publication.
        """

        publication = self.publication(version)
        weekly = self._published_week_result(publication.version, publication.week)
        return {
            "version": publication.version,
            "week": publication.week,
            "ledger_seq": publication.ledger_seq,
            "weekly": weekly.as_dict(),
            "daily": [item.as_dict() for item in weekly.days],
            "workbook": publication.as_dict(),
        }

    def iter_details(
        self, version: int, *, batch_size: Optional[int] = None
    ) -> Iterator[DetailRecord]:
        """Stream the detail rows for a version from disk.

        Rows are yielded in bounded batches, so a publication with hundreds of
        thousands of corrections doesn't need a matching Python list.
        """

        publication = self.publication(version)
        conn = self._connection()
        cursor = conn.execute(
            """
            SELECT version, seq, day, week, document_id, ticket_no, valid_from,
                   valid_to, revision, action, numerator, denominator
            FROM pub_details WHERE version = ? ORDER BY day, seq
            """,
            (publication.version,),
        )
        size = batch_size or self.batch_size
        while True:
            rows = cursor.fetchmany(size)
            if not rows:
                break
            for row in rows:
                yield self._detail_from_row(row)

    def detail_count(self, version: int) -> int:
        conn = self._connection()
        row = conn.execute(
            "SELECT COUNT(*) FROM pub_details WHERE version = ?", (int(version),)
        ).fetchone()
        return int(row[0])

    def iter_sealed_details(self, value: Any) -> Iterator[DetailRecord]:
        """Stream the frozen detail body for a sealed day."""

        day = normalize_day(value)
        conn = self._connection()
        cursor = conn.execute(
            """
            SELECT day, seq, document_id, ticket_no, valid_from, valid_to,
                   revision, action, numerator, denominator
            FROM sealed_details WHERE day = ? ORDER BY seq
            """,
            (day.isoformat(),),
        )
        while True:
            rows = cursor.fetchmany(self.batch_size)
            if not rows:
                break
            for row in rows:
                yield DetailRecord(
                    version=0,
                    event_seq=int(row["seq"]),
                    day=_as_date(row["day"], "day"),
                    week=normalize_week(_as_date(row["day"], "day")),
                    document_id=row["document_id"],
                    ticket_no=row["ticket_no"],
                    valid_from=_as_date(row["valid_from"], "valid_from"),
                    valid_to=_as_date(row["valid_to"], "valid_to"),
                    revision=int(row["revision"]),
                    action=Action(row["action"]),
                    numerator=int(row["numerator"]),
                    denominator=int(row["denominator"]),
                )

    @staticmethod
    def _detail_from_row(row: sqlite3.Row) -> DetailRecord:
        return DetailRecord(
            version=int(row["version"]),
            event_seq=int(row["seq"]),
            day=_as_date(row["day"], "day"),
            week=row["week"],
            document_id=row["document_id"],
            ticket_no=row["ticket_no"],
            valid_from=_as_date(row["valid_from"], "valid_from"),
            valid_to=_as_date(row["valid_to"], "valid_to"),
            revision=int(row["revision"]),
            action=Action(row["action"]),
            numerator=int(row["numerator"]),
            denominator=int(row["denominator"]),
        )
