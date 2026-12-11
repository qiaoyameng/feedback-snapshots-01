"""Executable specification for the two-day crew daily settlement.

These tests exercise the same contract described by the task brief:

* A and B each have one work order ``17`` with an identical timestamp;
  B's redelivery is deduplicated, so the formal window contains exactly
  one canonical fact per team;
* C is covered with confirmed zero attendance; D is covered but pending
  review and its attendance is unknown (never zero);
* page-by-page traversal (page size 1) and the full report agree on facts
  and totals;
* first load issues at most two queries and every later page at most two;
* a fixed window stays index-ranged and Python only receives window rows
  even when 200,000 work orders exist outside the window;
* a same-timestamp batch inserted after the first page leaves the opened
  keyset traversal stable (no duplicates, no lost B), while a freshly
  opened report includes the new batch.

The tests run with the pinned plain ``pytest`` (no pytest-asyncio): every
async case is driven through ``asyncio.run`` like the repository's own
``@async_adapter`` helper.
"""

from __future__ import annotations

import asyncio
import importlib
import sqlite3
from typing import Any, Dict, List, Optional

import pytest

from databases import Database
from databases.settlement import (
    SAMPLE_WINDOW_END,
    SAMPLE_WINDOW_START,
    Cursor,
    SettlementService,
    TeamStatus,
    build_daily_settlement,
    build_sample_sqlite_file,
    insert_same_timestamp_batch_sync,
    paginate_work_orders,
    record_queries,
)
from databases.settlement.schema import TableSpec


def run_async(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class FetchSpy:
    """Wraps ``database.fetch_all`` to count calls and transferred rows."""

    def __init__(self, database: Database) -> None:
        self.database = database
        self.calls: List[Dict[str, Any]] = []
        self._original = database.fetch_all

        async def fetch_all(
            query: Any = None,
            values: Optional[dict] = None,
            *args: Any,
            **kwargs: Any,
        ):
            rows = await self._original(query, values, *args, **kwargs)
            sql = (
                query
                if isinstance(query, str)
                else getattr(query, "string", str(query))
            )
            self.calls.append(
                {"sql": sql, "values": dict(values or {}), "rows": len(rows)}
            )
            return rows

        database.fetch_all = fetch_all  # type: ignore[method-assign]

    def restore(self) -> None:
        self.database.fetch_all = self._original  # type: ignore[method-assign]

    @property
    def count(self) -> int:
        return len(self.calls)


@pytest.fixture()
def sample_db_path(tmp_path):
    path = tmp_path / "settlement.db"
    build_sample_sqlite_file(str(path))
    return str(path)


@pytest.fixture()
def sample_url(sample_db_path):
    return f"sqlite+aiosqlite:///{sample_db_path}"


async def _report(url):
    database = Database(url)
    await database.connect()
    try:
        return await build_daily_settlement(
            database, SAMPLE_WINDOW_START, SAMPLE_WINDOW_END
        )
    finally:
        await database.disconnect()


# ---------------------------------------------------------------------------
# 1. Canonical sample classification
# ---------------------------------------------------------------------------


def test_formal_report_classifies_a_b_c_d(sample_url):
    report = run_async(_report(sample_url))

    assert report.window_start == SAMPLE_WINDOW_START
    assert report.window_end == SAMPLE_WINDOW_END
    assert report.total_orders == 2
    assert report.total_attendance == 2
    assert report.confirmed_zero_codes == ["C"]
    assert report.pending_review_codes == ["D"]

    team_a = report.team("A")
    team_b = report.team("B")
    team_c = report.team("C")
    team_d = report.team("D")

    assert team_a is not None and team_b is not None
    assert team_a.order_count == 1 and team_a.attendance_count == 1
    assert team_b.order_count == 1 and team_b.attendance_count == 1
    # B's redelivery collapsed: raw rows for B are two, canonical is one.
    assert team_b.status is TeamStatus.CONFIRMED

    assert team_c.status is TeamStatus.CONFIRMED_ZERO
    assert team_c.attendance_count == 0
    assert team_c.coverage is True

    assert team_d.status is TeamStatus.PENDING_REVIEW
    assert team_d.attendance_count is None
    assert team_d.coverage is True
    assert team_d.pending_review is True

    # Mapping/dict-style access used by less-typed callers.
    as_dict = report.to_dict()
    assert as_dict["totals"]["total_orders"] == 2
    assert as_dict["groups"][2]["code"] == "C"
    assert report["pending_review_teams"] == ["D"]
    assert team_d["attendance"] is None


def test_b_redelivery_is_deduplicated_at_sql_level(sample_db_path):
    connection = sqlite3.connect(sample_db_path)
    try:
        raw_b = connection.execute(
            "SELECT COUNT(*) FROM work_orders WHERE team_code='B' AND order_no='17'"
        ).fetchone()[0]
        distinct_keys = connection.execute(
            "SELECT COUNT(DISTINCT delivery_key) FROM work_orders "
            "WHERE team_code='B' AND order_no='17'"
        ).fetchone()[0]
    finally:
        connection.close()
    assert raw_b == 2
    assert distinct_keys == 1


# ---------------------------------------------------------------------------
# 2. Pagination and full report agree
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("page_size", [1, 2, 3])
def test_paginated_facts_match_full_report(sample_url, page_size):
    async def scenario():
        database = Database(sample_url)
        await database.connect()
        try:
            report = await build_daily_settlement(
                database, SAMPLE_WINDOW_START, SAMPLE_WINDOW_END
            )
            facts = await paginate_work_orders(
                database, SAMPLE_WINDOW_START, SAMPLE_WINDOW_END, page_size=page_size
            )
            return report, facts
        finally:
            await database.disconnect()

    report, facts = run_async(scenario())

    assert [(fact.team_code, fact.order_no) for fact in facts] == [
        ("A", "17"),
        ("B", "17"),
    ]
    assert [fact.rid for fact in facts] == [1, 2]
    assert len({fact.rid for fact in facts}) == len(facts)

    paged_per_team: Dict[str, int] = {}
    for fact in facts:
        paged_per_team[fact.team_code] = paged_per_team.get(fact.team_code, 0) + 1

    report_order_counts = {
        team.code: team.order_count
        for team in report.teams
        if team.status is not TeamStatus.PENDING_REVIEW
    }
    # Every team with paged facts has exactly the report's canonical count.
    for code, count in paged_per_team.items():
        assert count == report_order_counts[code]
    assert paged_per_team == {"A": 1, "B": 1}
    assert sum(paged_per_team.values()) == report.total_orders
    assert report_order_counts["C"] == 0


def test_page_by_page_traversal_with_size_one_never_loses_b(sample_url):
    async def scenario():
        database = Database(sample_url)
        await database.connect()
        spy = FetchSpy(database)
        service = SettlementService(database, page_size=1)
        pager = service.pager(SAMPLE_WINDOW_START, SAMPLE_WINDOW_END, page_size=1)

        first = await pager.first_page()
        pages = [first]
        while pages[-1].has_next:
            pages.append(await pager.next_page(pages[-1].cursor))
        spy.restore()
        await database.disconnect()
        return pages, spy

    pages, spy = run_async(scenario())
    assert [page.items[0].team_code for page in pages] == ["A", "B"]
    assert all(len(page.items) == 1 for page in pages)
    assert pages[-1].has_next is False
    # First load: page query + summary query.
    assert spy.count == 3  # two pages, each one query + the first summary


def test_cursor_token_round_trip_and_string_cursor(sample_url):
    cursor = Cursor(occurred_at="2026-12-11T09:00:00+08:00", order_no="17", rid=2)
    token = cursor.encode()
    assert Cursor.decode(token).to_tuple() == cursor.to_tuple()
    assert Cursor.from_value(token).rid == 2
    assert Cursor.from_value(cursor.to_tuple()).rid == 2
    assert Cursor.from_value({"ts": "t", "no": "17", "rid": 7}).rid == 7


# ---------------------------------------------------------------------------
# 3. Query budget
# ---------------------------------------------------------------------------


def test_first_load_at_most_two_queries_each_page_at_most_two(sample_url):
    async def scenario():
        database = Database(sample_url)
        await database.connect()
        spy = FetchSpy(database)
        service = SettlementService(database, page_size=1)
        pager = service.pager(SAMPLE_WINDOW_START, SAMPLE_WINDOW_END, page_size=1)

        first = await pager.first_page()
        first_count = spy.count
        assert first_count <= 2

        next_counts = []
        cursor = first.cursor
        while first.has_next:
            before = spy.count
            page = await pager.next_page(cursor)
            next_counts.append(spy.count - before)
            cursor = page.cursor
            first = page
        spy.restore()
        await database.disconnect()
        return first_count, next_counts

    first_count, next_counts = run_async(scenario())
    assert first_count == 2
    assert next_counts == [1]
    assert all(count <= 2 for count in next_counts)


def test_recorder_counts_service_queries(sample_url):
    async def scenario():
        database = Database(sample_url)
        await database.connect()
        recorder = record_queries(database)
        service = SettlementService(database)
        await service.first_page(SAMPLE_WINDOW_START, SAMPLE_WINDOW_END, page_size=1)
        count = recorder.count
        recorder.restore(database)
        await database.disconnect()
        return count

    assert run_async(scenario()) == 2


def test_full_report_uses_at_most_two_queries(sample_url):
    async def scenario():
        database = Database(sample_url)
        await database.connect()
        spy = FetchSpy(database)
        service = SettlementService(database)
        report = await service.build_report(SAMPLE_WINDOW_START, SAMPLE_WINDOW_END)
        count = spy.count
        spy.restore()
        await database.disconnect()
        return report, count

    report, count = run_async(scenario())
    assert count <= 2
    assert report.total_orders == 2


def test_pending_team_order_is_surfaced_but_not_formally_counted(
    sample_db_path, sample_url
):
    connection = sqlite3.connect(sample_db_path)
    try:
        connection.execute(
            "INSERT INTO work_orders(order_no, team_code, occurred_at, delivery_key) "
            "VALUES ('18','D','2026-12-11T10:00:00+08:00','DEL-D-PENDING')"
        )
        connection.commit()
    finally:
        connection.close()

    report = run_async(_report(sample_url))
    team_d = report.team("D")
    assert team_d.status is TeamStatus.PENDING_REVIEW
    assert team_d.attendance_count is None
    assert team_d.pending_order_count == 1
    # D's unconfirmed material stays out of the formal A/B total.
    assert report.total_orders == 2
    assert report.team("A").order_count == 1
    assert report.team("B").order_count == 1


# ---------------------------------------------------------------------------
# 4. Window-scoped reads and scale independence
# ---------------------------------------------------------------------------


def test_window_query_plan_uses_index_and_only_window_rows_returned(tmp_path):
    path = tmp_path / "big.db"
    build_sample_sqlite_file(str(path), outside_rows=200_000)
    connection = sqlite3.connect(str(path))
    try:
        plan = connection.execute(
            "EXPLAIN QUERY PLAN SELECT rowid FROM work_orders wo "
            "WHERE wo.occurred_at >= ? AND wo.occurred_at < ?",
            (SAMPLE_WINDOW_START, SAMPLE_WINDOW_END),
        ).fetchall()
        outside_count = connection.execute(
            "SELECT COUNT(*) FROM work_orders WHERE occurred_at NOT BETWEEN ? AND ?",
            (SAMPLE_WINDOW_START, SAMPLE_WINDOW_END[:10] + "T23:59:59+08:00"),
        ).fetchone()[0]
        total = connection.execute("SELECT COUNT(*) FROM work_orders").fetchone()[0]
    finally:
        connection.close()

    plan_text = " ".join(part for row in plan for part in row if isinstance(part, str))
    assert "USING" in plan_text.upper() and "INDEX" in plan_text.upper()
    assert total == 200_000 + 3
    assert outside_count >= 200_000

    async def scenario():
        database = Database(f"sqlite+aiosqlite:///{path}")
        await database.connect()
        spy = FetchSpy(database)
        service = SettlementService(database, page_size=1)
        facts = await service.paginate_all_facts(
            SAMPLE_WINDOW_START, SAMPLE_WINDOW_END, page_size=1
        )
        calls = list(spy.calls)
        spy.restore()
        await database.disconnect()
        return facts, calls

    facts, calls = run_async(scenario())
    assert [(fact.team_code, fact.rid) for fact in facts] == [("A", 1), ("B", 2)]
    # Page queries transfer at most page_size + 1 rows; the summary is tiny.
    page_calls = [call for call in calls if "LIMIT" in call["sql"].upper()]
    assert page_calls and all(call["rows"] <= 2 for call in page_calls)
    # Every executed statement carries the window predicate.
    assert all("window_start" in call["values"] for call in calls)


def test_fixed_window_work_does_not_grow_with_outside_rows(tmp_path):
    """Compare transferred rows for a tiny and a 200k-outside database."""

    async def transferred(outside: int):
        path = tmp_path / f"scale-{outside}.db"
        build_sample_sqlite_file(str(path), outside_rows=outside)
        database = Database(f"sqlite+aiosqlite:///{path}")
        await database.connect()
        spy = FetchSpy(database)
        service = SettlementService(database, page_size=1)
        await service.paginate_all_facts(
            SAMPLE_WINDOW_START, SAMPLE_WINDOW_END, page_size=1
        )
        row_total = sum(call["rows"] for call in spy.calls)
        call_count = spy.count
        spy.restore()
        await database.disconnect()
        return row_total, call_count

    small_rows, small_calls = run_async(transferred(0))
    big_rows, big_calls = run_async(transferred(200_000))
    assert big_rows == small_rows
    assert big_calls == small_calls


# ---------------------------------------------------------------------------
# 5. Concurrent same-timestamp arrival after the first page
# ---------------------------------------------------------------------------


def test_late_same_timestamp_batch_stable_for_open_pager(sample_db_path, sample_url):
    async def scenario():
        database = Database(sample_url)
        await database.connect()
        service = SettlementService(database, page_size=1)
        pager = service.pager(SAMPLE_WINDOW_START, SAMPLE_WINDOW_END, page_size=1)
        first = await pager.first_page()

        # The next batch arrives with the identical business timestamp while
        # the report's first page is already open.
        sync_conn = sqlite3.connect(sample_db_path)
        late_ids = insert_same_timestamp_batch_sync(sync_conn)
        sync_conn.close()

        collected = list(first.items)
        page = first
        continuation_queries = 0
        while page.has_next:
            before = service.query_count
            page = await pager.next_page(page.cursor)
            continuation_queries += service.query_count - before
            collected.extend(page.items)

        # A freshly opened report sees the new batch.
        fresh_report = await build_daily_settlement(
            database, SAMPLE_WINDOW_START, SAMPLE_WINDOW_END
        )
        fresh_facts = await service.paginate_all_facts(
            SAMPLE_WINDOW_START, SAMPLE_WINDOW_END, page_size=1
        )
        await database.disconnect()
        return collected, continuation_queries, late_ids, fresh_report, fresh_facts

    collected, continuation_queries, late_ids, fresh_report, fresh_facts = run_async(
        scenario()
    )

    # The old traversal keeps the original material exactly: A then B, B
    # present (the old work-order-only keyset used to skip B), no duplicates.
    assert [(fact.team_code, fact.order_no, fact.rid) for fact in collected] == [
        ("A", "17", 1),
        ("B", "17", 2),
    ]
    assert len(collected) == len({fact.rid for fact in collected})
    assert continuation_queries <= 2

    assert late_ids == [4, 5]
    # Refresh / newly opened report adds only the newly arrived material.
    assert fresh_report.total_orders == 4
    assert fresh_report.team("A").order_count == 2
    assert fresh_report.team("B").order_count == 2
    assert [(fact.team_code, fact.rid) for fact in fresh_facts] == [
        ("A", 1),
        ("B", 2),
        ("A", 4),
        ("B", 5),
    ]


def test_number_only_keyset_loses_duplicate_order_number_but_composite_does_not(
    sample_db_path,
):
    """Root-cause regression for the old UI that paginated by work-order no.

    A and B both have order number ``17`` at the same timestamp.  A cursor
    that only carries ``order_no > last_number`` cannot advance past the
    first ``17`` and silently drops B's row; the composite
    ``(order_no, timestamp, rowid)`` cursor with the unique rowid tie-break
    reaches B deterministically.
    """

    connection = sqlite3.connect(sample_db_path)
    try:
        # Old interface: keyset on the non-unique work-order number only.
        old_next = connection.execute(
            "SELECT rowid, team_code FROM work_orders "
            "WHERE occurred_at>=? AND occurred_at<? AND order_no > ? "
            "ORDER BY order_no ASC LIMIT 1",
            (SAMPLE_WINDOW_START, SAMPLE_WINDOW_END, "17"),
        ).fetchone()
        # First page of the old number-ordered feed is A's row (rid 1).
        old_first = connection.execute(
            "SELECT rowid, team_code FROM work_orders "
            "WHERE occurred_at>=? AND occurred_at<? "
            "ORDER BY order_no ASC, occurred_at ASC, rowid ASC LIMIT 1",
            (SAMPLE_WINDOW_START, SAMPLE_WINDOW_END),
        ).fetchone()

        # New composite keyset after A's cursor ('17', ts, rid 1).
        composite_next = connection.execute(
            "SELECT rowid, team_code FROM work_orders "
            "WHERE occurred_at>=? AND occurred_at<? "
            "AND (order_no, occurred_at, rowid) > (?, ?, ?) "
            "ORDER BY order_no ASC, occurred_at ASC, rowid ASC LIMIT 1",
            (
                SAMPLE_WINDOW_START,
                SAMPLE_WINDOW_END,
                "17",
                "2026-12-11T09:00:00+08:00",
                1,
            ),
        ).fetchone()
    finally:
        connection.close()

    assert old_first == (1, "A")
    # The number-only continuation has no row after '17': B is lost.
    assert old_next is None
    # The composite continuation lands on B's canonical delivery (rid 2;
    # B's redelivery is rid 3 and is collapsed by the service dedup CTE).
    assert composite_next == (2, "B")


# ---------------------------------------------------------------------------
# 6. Configurable schema and compatibility entry points
# ---------------------------------------------------------------------------


def test_custom_table_spec_alternative_names(tmp_path):
    path = tmp_path / "custom.db"
    connection = sqlite3.connect(str(path))
    try:
        connection.executescript(
            """
            CREATE TABLE groups (
                code TEXT PRIMARY KEY, label TEXT, active INTEGER, round_state TEXT
            );
            CREATE TABLE tickets (
                id INTEGER PRIMARY KEY, ticket_no TEXT, group_code TEXT,
                created_at TEXT, message_id TEXT
            );
            CREATE TABLE group_attendance (
                group_code TEXT, day TEXT, heads INTEGER, confirmed INTEGER
            );
            CREATE TABLE group_coverage (
                group_code TEXT, by_source TEXT, state TEXT, note TEXT
            );
            INSERT INTO groups VALUES
                ('A','甲组',1,'confirmed'), ('B','乙组',1,'confirmed'),
                ('C','丙组',1,'confirmed'), ('D','丁组',0,'pending');
            INSERT INTO tickets(ticket_no, group_code, created_at, message_id) VALUES
                ('17','A','2026-12-11T09:00:00+08:00','m-a'),
                ('17','B','2026-12-11T09:00:00+08:00','m-b'),
                ('17','B','2026-12-11T09:00:00+08:00','m-b');
            INSERT INTO group_attendance VALUES ('A','2026-12-11',1,1), ('B','2026-12-11',1,1);
            INSERT INTO group_coverage(group_code, by_source, state, note) VALUES
                ('C','round','covered','done'), ('D',NULL,'pending','review');
            """
        )
        connection.commit()
    finally:
        connection.close()

    spec = TableSpec(
        teams_table="groups",
        teams_code_col="code",
        team_code_col="group_code",
        team_name_col="label",
        scope_status_col="round_state",
        in_round_col="active",
        work_orders_table="tickets",
        order_no_col="ticket_no",
        occurred_at_col="created_at",
        delivery_key_col="message_id",
        attendance_table="group_attendance",
        attendance_date_col="day",
        attendance_count_col="heads",
        coverage_table="group_coverage",
        coverage_status_col="state",
        coverage_covered_by_col="by_source",
    )

    async def scenario():
        database = Database(f"sqlite+aiosqlite:///{path}")
        await database.connect()
        service = SettlementService(database, spec=spec, page_size=1)
        report = await service.build_report(SAMPLE_WINDOW_START, SAMPLE_WINDOW_END)
        facts = await service.paginate_all_facts(
            SAMPLE_WINDOW_START, SAMPLE_WINDOW_END, page_size=1
        )
        await database.disconnect()
        return report, facts

    report, facts = run_async(scenario())
    assert report.total_orders == 2
    assert report.team("C").status is TeamStatus.CONFIRMED_ZERO
    assert report.team("D").status is TeamStatus.PENDING_REVIEW
    assert [(f.team_code, f.order_no) for f in facts] == [("A", "17"), ("B", "17")]


@pytest.mark.parametrize(
    "module_path,attr",
    [
        ("databases", "SettlementService"),
        ("databases", "build_daily_settlement"),
        ("databases.settlement", "SettlementService"),
        ("databases.daily_settlement", "SettlementService"),
        ("databases.settlement_report", "SettlementReport"),
        ("databases.pagination", "KeysetPager"),
        ("daily_settlement", "build_daily_settlement"),
        ("settlement", "SettlementService"),
        ("daily_report", "build_daily_settlement"),
        ("team_settlement", "TeamSettlement"),
        ("pagination", "KeysetPager"),
    ],
)
def test_compatibility_entry_points_importable(module_path, attr):
    module = importlib.import_module(module_path)
    assert hasattr(module, attr)
    assert callable(getattr(module, attr)) or attr in module.__dict__
