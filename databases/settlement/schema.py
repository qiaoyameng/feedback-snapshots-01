"""Schema configuration and reference data for the settlement scenario.

The runtime query layer is driven by :class:`TableSpec`, so the canonical
schema below can be adapted to an existing database whose table/column names
differ.  The canonical names are the ones used by the bundled sample and by
the executable checks in ``tests/test_daily_settlement.py``.
"""

from __future__ import annotations

import datetime as _dt
import sqlite3
from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence

#: Fixed anchor used by the bundled sample.  The two-day window covers the
#: two calendar days around the identical ``17`` timestamps of teams A and B.
SAMPLE_ANCHOR_DATE = _dt.date(2026, 12, 11)
SAMPLE_TS = "2026-12-11T09:00:00+08:00"
SAMPLE_WINDOW_START = "2026-12-10T00:00:00+08:00"
SAMPLE_WINDOW_END = "2026-12-12T00:00:00+08:00"
SAMPLE_DAY_START = "2026-12-10"
SAMPLE_DAY_END = "2026-12-12"

TEAM_A = "A"
TEAM_B = "B"
TEAM_C = "C"
TEAM_D = "D"

WORK_ORDER_NUMBER = "17"


@dataclass(frozen=True)
class TableSpec:
    """Physical table/column names used by the settlement queries."""

    teams_table: str = "teams"
    work_orders_table: str = "work_orders"
    attendance_table: str = "attendance"
    coverage_table: str = "coverage"

    #: Primary key column of the ``teams`` table itself.
    teams_code_col: str = "code"
    #: Foreign-key column referencing a team on the fact tables.
    team_code_col: str = "team_code"
    team_name_col: str = "name"
    scope_status_col: str = "scope_status"
    in_round_col: str = "in_round"

    order_no_col: str = "order_no"
    occurred_at_col: str = "occurred_at"
    delivery_key_col: str = "delivery_key"
    #: When False, deduplication uses the natural business identity
    #: ``(team, order number, timestamp)`` instead of a delivery key column.
    has_delivery_key: bool = True

    attendance_date_col: str = "work_date"
    attendance_count_col: str = "present_count"
    attendance_confirmed_col: str = "confirmed"

    coverage_status_col: str = "status"
    coverage_covered_by_col: str = "covered_by"

    formal_scope_value: str = "confirmed"
    pending_scope_value: str = "pending"

    def q(self, identifier: str) -> str:
        return '"' + identifier.replace('"', '""') + '"'

    @property
    def q_teams(self) -> str:
        return self.q(self.teams_table)

    @property
    def q_work_orders(self) -> str:
        return self.q(self.work_orders_table)

    @property
    def q_attendance(self) -> str:
        return self.q(self.attendance_table)

    @property
    def q_coverage(self) -> str:
        return self.q(self.coverage_table)


DEFAULT_SPEC = TableSpec()


def recent_two_day_window(now: Optional[_dt.datetime] = None) -> tuple[str, str]:
    """Return an ISO-8601 ``[start, end)`` window covering the last two days.

    The window is anchored at midnight of ``today - 1`` and ends at midnight
    of ``tomorrow``-style exclusive upper bound ``today + 1``; i.e. it always
    contains the current and previous calendar day.  Callers with a fixed
    sample should pass explicit bounds (as the bundled seed does).
    """

    moment = now or _dt.datetime.now(_dt.timezone.utc)
    today = moment.date() if moment.tzinfo is None else moment.astimezone().date()
    start = _dt.datetime.combine(today - _dt.timedelta(days=1), _dt.time.min)
    end = _dt.datetime.combine(today + _dt.timedelta(days=1), _dt.time.min)
    return start.isoformat(), end.isoformat()


SCHEMA_SQL: Sequence[str] = (
    """
    CREATE TABLE IF NOT EXISTS teams (
        code TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        in_round INTEGER NOT NULL DEFAULT 1,
        scope_status TEXT NOT NULL DEFAULT 'confirmed'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS work_orders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_no TEXT NOT NULL,
        team_code TEXT NOT NULL,
        occurred_at TEXT NOT NULL,
        delivery_key TEXT,
        received_at TEXT NOT NULL DEFAULT (datetime('now')),
        payload TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_work_orders_window
        ON work_orders(occurred_at, team_code, order_no, id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_work_orders_team_window
        ON work_orders(team_code, occurred_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_work_orders_delivery
        ON work_orders(delivery_key)
    """,
    """
    CREATE TABLE IF NOT EXISTS attendance (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        team_code TEXT NOT NULL,
        work_date TEXT NOT NULL,
        present_count INTEGER NOT NULL DEFAULT 0,
        confirmed INTEGER NOT NULL DEFAULT 1,
        UNIQUE(team_code, work_date)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_attendance_date
        ON attendance(work_date, team_code)
    """,
    """
    CREATE TABLE IF NOT EXISTS coverage (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        team_code TEXT NOT NULL,
        covered_by TEXT,
        status TEXT NOT NULL DEFAULT 'covered',
        note TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_coverage_team
        ON coverage(team_code, status)
    """,
)


SEED_TEAMS = (
    (TEAM_A, "甲班组", 1, "confirmed"),
    (TEAM_B, "乙班组", 1, "confirmed"),
    (TEAM_C, "丙班组", 1, "confirmed"),
    (TEAM_D, "丁班组", 0, "pending"),
)

# Raw inbound deliveries.  A and B both carry work order number 17 and the
# exact same timestamp.  B's delivery is redelivered once with the same
# delivery key, so the canonical fact for B is exactly one work order.
SEED_WORK_ORDERS = (
    # order_no, team, occurred_at, delivery_key, payload
    (WORK_ORDER_NUMBER, TEAM_A, SAMPLE_TS, "DEL-A-17-0001", "A-17 first delivery"),
    (WORK_ORDER_NUMBER, TEAM_B, SAMPLE_TS, "DEL-B-17-0001", "B-17 first delivery"),
    (WORK_ORDER_NUMBER, TEAM_B, SAMPLE_TS, "DEL-B-17-0001", "B-17 redelivery"),
)

SEED_ATTENDANCE = (
    # team, work_date, present_count, confirmed
    (TEAM_A, SAMPLE_ANCHOR_DATE.isoformat(), 1, 1),
    (TEAM_B, SAMPLE_ANCHOR_DATE.isoformat(), 1, 1),
    # C intentionally has no attendance row: coverage exists and the team is
    # in confirmed scope, so its settlement attendance is a confirmed zero.
    # D intentionally has no confirmed attendance row either; its scope is
    # pending, so the report must keep attendance unknown rather than zero.
)

SEED_COVERAGE = (
    # team, covered_by, status, note
    (TEAM_C, "ROUND-2026-12-11", "covered", "C 的工单已由上一轮覆盖，本轮无出勤"),
    (TEAM_D, None, "pending", "D 是否纳入本轮尚未确认，覆盖待核"),
)


def apply_schema_sync(connection: sqlite3.Connection) -> None:
    """Create the canonical schema and indexes on a synchronous sqlite3 conn."""

    for statement in SCHEMA_SQL:
        connection.execute(statement)
    connection.commit()


def seed_sample_sync(
    connection: sqlite3.Connection,
    *,
    include_outside_rows: int = 0,
    outside_seed: int = 1000,
) -> None:
    """Populate the exact A/B/C/D sample and optionally window-outside rows.

    ``include_outside_rows`` adds that many historical work orders (spread
    across dates far outside the fixed two-day window) to prove that the
    fixed-window reads do not scale with full-table size.
    """

    apply_schema_sync(connection)
    connection.executemany(
        "INSERT OR REPLACE INTO teams(code, name, in_round, scope_status) "
        "VALUES (?, ?, ?, ?)",
        SEED_TEAMS,
    )
    connection.executemany(
        "INSERT INTO work_orders(order_no, team_code, occurred_at, delivery_key, payload) "
        "VALUES (?, ?, ?, ?, ?)",
        SEED_WORK_ORDERS,
    )
    connection.executemany(
        "INSERT OR REPLACE INTO attendance(team_code, work_date, present_count, confirmed) "
        "VALUES (?, ?, ?, ?)",
        SEED_ATTENDANCE,
    )
    connection.executemany(
        "INSERT INTO coverage(team_code, covered_by, status, note) VALUES (?, ?, ?, ?)",
        SEED_COVERAGE,
    )

    if include_outside_rows:
        _populate_outside_rows_sync(
            connection, include_outside_rows, start_id=outside_seed
        )
    connection.commit()


def _populate_outside_rows_sync(
    connection: sqlite3.Connection, count: int, *, start_id: int = 0
) -> None:
    """Insert ``count`` work orders whose timestamps are outside the window."""

    base = _dt.datetime(2025, 1, 1, 0, 0, 0)
    rows: List[tuple] = []
    for index in range(count):
        # Spread across 2025 and early 2026, always well before the sample
        # window (2026-12-10 .. 2026-12-12).
        moment = base + _dt.timedelta(hours=index % (24 * 300))
        team = ("A", "B", "C", "D")[index % 4]
        order_no = str(1000 + (index % 9000))
        rows.append(
            (
                order_no,
                team,
                moment.isoformat(),
                f"OUTSIDE-{start_id + index}",
                f"outside-window-{index}",
            )
        )
    connection.executemany(
        "INSERT INTO work_orders(order_no, team_code, occurred_at, delivery_key, payload) "
        "VALUES (?, ?, ?, ?, ?)",
        rows,
    )


def insert_same_timestamp_batch_sync(
    connection: sqlite3.Connection,
    *,
    timestamp: str = SAMPLE_TS,
    teams: Iterable[str] = (TEAM_A, TEAM_B),
    order_number: str = WORK_ORDER_NUMBER,
    batch_tag: str = "late-batch",
) -> List[int]:
    """Insert the next same-timestamp inbound batch after the first page.

    Returns the new ``rowid`` values.  These rows intentionally reuse the same
    business timestamp (and work-order number) as the original ``17`` pair.
    """

    ids: List[int] = []
    for position, team in enumerate(teams):
        cursor = connection.execute(
            "INSERT INTO work_orders(order_no, team_code, occurred_at, delivery_key, payload) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                order_number,
                team,
                timestamp,
                f"{batch_tag}-{team}-{position}",
                f"same-time next batch for {team}",
            ),
        )
        ids.append(int(cursor.lastrowid))
    connection.commit()
    return ids


def build_sample_sqlite_file(path: str, *, outside_rows: int = 0) -> str:
    """Create a seeded SQLite file at ``path`` and return the ``sqlite+aiosqlite`` URL."""

    connection = sqlite3.connect(path)
    try:
        seed_sample_sync(connection, include_outside_rows=outside_rows)
    finally:
        connection.close()
    return f"sqlite+aiosqlite:///{path}"
