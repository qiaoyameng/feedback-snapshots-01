"""Async daily-settlement service built on :mod:`databases`.

The service exposes two read paths over the same fixed two-day window:

* :meth:`SettlementService.build_report` -- the complete formal settlement
  (per-team facts, confirmed-zero and pending-review states, totals);
* :meth:`SettlementService.first_page` / :meth:`SettlementService.next_page`
  -- stable composite keyset pagination over deduplicated work-order facts.

Query budget (verified by ``tests/test_daily_settlement.py``)::

    first load  -> at most 2 SELECT statements (page + snapshot summary)
    every page  -> at most 2 SELECT statements (in practice one page query)

All window predicates and the keyset/cutoff predicates are pushed into SQL, so
rows outside the window (for example 200,000 historical work orders) are never
transferred to Python and the fixed-window work does not grow with the full
table size when the window columns are indexed.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from databases.core import Database

from .model import (
    TOTAL_MARKER,
    Cursor,
    OrderSummary,
    Page,
    SettlementReport,
    TeamSettlement,
    TeamStatus,
    WorkOrderFact,
)
from .schema import DEFAULT_SPEC, TableSpec


# ---------------------------------------------------------------------------
# Query recording helpers
# ---------------------------------------------------------------------------


class QueryRecorder:
    """Collects every SQL statement executed through a wrapped ``Database``."""

    def __init__(self) -> None:
        self.queries: List[Dict[str, Any]] = []
        self._originals: Dict[str, Any] = {}

    @property
    def count(self) -> int:
        return len(self.queries)

    def sql_texts(self) -> List[str]:
        return [entry["sql"] for entry in self.queries]

    def install(self, database: Database) -> "QueryRecorder":
        for method_name in ("fetch_all", "fetch_one", "fetch_val", "execute"):
            original = getattr(database, method_name)
            self._originals[method_name] = original
            recorder = self

            def make_wrapper(
                name: str, original_call: Callable[..., Any]
            ) -> Callable[..., Any]:
                async def wrapper(
                    query: Any = None,
                    values: Optional[dict] = None,
                    *args: Any,
                    **kwargs: Any,
                ) -> Any:
                    sql = (
                        query
                        if isinstance(query, str)
                        else getattr(query, "string", str(query))
                    )
                    recorder.queries.append(
                        {"method": name, "sql": sql, "values": dict(values or {})}
                    )
                    return await original_call(query, values, *args, **kwargs)

                return wrapper

            setattr(database, method_name, make_wrapper(method_name, original))
        return self

    def restore(self, database: Database) -> None:
        for method_name, original in self._originals.items():
            setattr(database, method_name, original)
        self._originals.clear()

    def __enter__(self) -> "QueryRecorder":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        database = getattr(self, "_database", None)
        if database is not None:
            self.restore(database)

    async def __aenter__(self) -> "QueryRecorder":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


def record_queries(database: Database) -> QueryRecorder:
    """Install a :class:`QueryRecorder` on ``database`` and return it."""

    recorder = QueryRecorder()
    recorder.install(database)
    recorder._database = database  # type: ignore[attr-defined]
    return recorder


# ---------------------------------------------------------------------------
# SQL builders
# ---------------------------------------------------------------------------


class SettlementQueries:
    """Build the small set of SQL statements used by the service."""

    def __init__(
        self, spec: TableSpec = DEFAULT_SPEC, formal_scope_only: bool = True
    ) -> None:
        self.spec = spec
        self.formal_scope_only = formal_scope_only

    def _identity(self) -> str:
        spec = self.spec
        natural = (
            f"{spec.q('wo')}.{spec.q(spec.team_code_col)} || '#' || "
            f"{spec.q('wo')}.{spec.q(spec.order_no_col)} || '#' || "
            f"{spec.q('wo')}.{spec.q(spec.occurred_at_col)}"
        )
        if not spec.has_delivery_key:
            return natural
        return f"COALESCE({spec.q(spec.delivery_key_col)}, {natural})"

    def _scope_predicate(self, alias: str = "wo") -> str:
        spec = self.spec
        if not self.formal_scope_only:
            return ""
        return (
            f"AND EXISTS (SELECT 1 FROM {spec.q_teams} t "
            f"WHERE t.{spec.q(spec.teams_code_col)} = {alias}.{spec.q(spec.team_code_col)} "
            f"AND t.{spec.q(spec.scope_status_col)} = :formal_scope "
            f"AND COALESCE(t.{spec.q(spec.in_round_col)}, 1) = 1)"
        )

    def canonical_cte(self) -> str:
        spec = self.spec
        identity = self._identity()
        return f"""
WITH canonical AS (
    SELECT
        "rowid" AS rid,
        wo.{spec.q(spec.team_code_col)} AS team_code,
        wo.{spec.q(spec.order_no_col)} AS order_no,
        wo.{spec.q(spec.occurred_at_col)} AS occurred_at,
        {identity} AS identity,
        ROW_NUMBER() OVER (
            PARTITION BY wo.{spec.q(spec.team_code_col)}, {identity}
            ORDER BY "rowid"
        ) AS dedup_rn
    FROM {spec.q_work_orders} wo
    WHERE wo.{spec.q(spec.occurred_at_col)} >= :window_start
      AND wo.{spec.q(spec.occurred_at_col)} < :window_end
      {self._scope_predicate()}
),
facts AS (
    SELECT rid, team_code, order_no, occurred_at
    FROM canonical
    WHERE dedup_rn = 1
)
"""

    def order_summary_sql(self) -> str:
        cte = self.canonical_cte()
        return f"""
{cte}
SELECT team_code, COUNT(*) AS order_count, MAX(rid) AS max_rid
FROM facts
GROUP BY team_code
UNION ALL
SELECT :total_marker AS team_code, COUNT(*) AS order_count, MAX(rid) AS max_rid
FROM facts
""".strip()

    def first_page_sql(self) -> str:
        cte = self.canonical_cte()
        return f"""
{cte}
SELECT rid, team_code, order_no, occurred_at
FROM facts
ORDER BY order_no ASC, occurred_at ASC, rid ASC
LIMIT :page_size
""".strip()

    def next_page_sql(self) -> str:
        cte = self.canonical_cte()
        return f"""
{cte}
SELECT rid, team_code, order_no, occurred_at
FROM facts
WHERE rid <= :snapshot_max_rid
  AND (order_no, occurred_at, rid) > (:cursor_no, :cursor_ts, :cursor_rid)
ORDER BY order_no ASC, occurred_at ASC, rid ASC
LIMIT :page_size
""".strip()

    def team_status_sql(self) -> str:
        spec = self.spec
        return f"""
SELECT
    t.{spec.q(spec.teams_code_col)} AS team_code,
    t.{spec.q(spec.team_name_col)} AS team_name,
    t.{spec.q(spec.scope_status_col)} AS scope_status,
    COALESCE(t.{spec.q(spec.in_round_col)}, 1) AS in_round,
    COALESCE(a.attendance_count, 0) AS attendance_count,
    CASE WHEN a.team_code IS NULL THEN 0 ELSE 1 END AS has_attendance_rows,
    COALESCE(c.coverage_count, 0) AS coverage_count,
    c.coverage_status AS coverage_status,
    (
        SELECT COUNT(*)
        FROM {spec.q_work_orders} wo2
        WHERE wo2.{spec.q(spec.team_code_col)} = t.{spec.q(spec.teams_code_col)}
          AND wo2.{spec.q(spec.occurred_at_col)} >= :window_start
          AND wo2.{spec.q(spec.occurred_at_col)} < :window_end
          AND NOT EXISTS (
              SELECT 1 FROM {spec.q_teams} t2
              WHERE t2.{spec.q(spec.teams_code_col)} = wo2.{spec.q(spec.team_code_col)}
                AND t2.{spec.q(spec.scope_status_col)} = :formal_scope
                AND COALESCE(t2.{spec.q(spec.in_round_col)}, 1) = 1
          )
    ) AS pending_order_count
FROM {spec.q_teams} t
LEFT JOIN (
    SELECT {spec.q(spec.team_code_col)} AS team_code,
           SUM({spec.q(spec.attendance_count_col)}) AS attendance_count
    FROM {spec.q_attendance}
    WHERE {spec.q(spec.attendance_date_col)} >= :day_start
      AND {spec.q(spec.attendance_date_col)} < :day_end
      AND COALESCE({spec.q(spec.attendance_confirmed_col)}, 1) = 1
    GROUP BY {spec.q(spec.team_code_col)}
) a ON a.team_code = t.{spec.q(spec.teams_code_col)}
LEFT JOIN (
    SELECT {spec.q(spec.team_code_col)} AS team_code,
           COUNT(*) AS coverage_count,
           MAX({spec.q(spec.coverage_status_col)}) AS coverage_status
    FROM {spec.q_coverage}
    GROUP BY {spec.q(spec.team_code_col)}
) c ON c.team_code = t.{spec.q(spec.teams_code_col)}
ORDER BY t.{spec.q(spec.teams_code_col)}
""".strip()


# ---------------------------------------------------------------------------
# Pager session
# ---------------------------------------------------------------------------


@dataclass
class SettlementPager:
    """Stateful stable keyset pager for one opened settlement report.

    The snapshot watermark (``snapshot_max_rid``) is established by the
    summary query that accompanies the first page.  Later pages pin every
    query to ``rid <= snapshot_max_rid``, so rows that arrive after the first
    page (even with the same timestamp) cannot shift or duplicate the open
    traversal.  Opening a new pager establishes a fresh watermark and sees the
    newly arrived material.
    """

    service: "SettlementService"
    window_start: str
    window_end: str
    page_size: int = 1
    page_index: int = 0
    snapshot_max_rid: int = 0
    summary: Optional[OrderSummary] = None
    _last_cursor: Optional[Cursor] = field(default=None, repr=False)
    _finished: bool = False

    @property
    def queries(self) -> int:
        return self.service.query_count

    async def first_page(self) -> Page:
        return await self.service._first_page_for(self)

    async def next_page(self, cursor: Any = None) -> Page:
        if cursor is None:
            cursor = self._last_cursor
        return await self.service._next_page_for(self, Cursor.from_value(cursor))

    async def iter_pages(self):
        page = await self.first_page()
        yield page
        while page.has_next:
            page = await self.next_page(page.cursor)
            yield page

    async def all_facts(self) -> List[WorkOrderFact]:
        facts: List[WorkOrderFact] = []
        async for page in self.iter_pages():
            facts.extend(page.items)
        return facts


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class SettlementService:
    """Read-side service for the two-day crew daily settlement."""

    def __init__(
        self,
        database: Database,
        spec: Optional[TableSpec] = None,
        *,
        formal_scope_only: bool = True,
        page_size: int = 1,
    ) -> None:
        self.database = database
        self.spec = spec or DEFAULT_SPEC
        self.queries = SettlementQueries(self.spec, formal_scope_only=formal_scope_only)
        self.default_page_size = max(1, int(page_size))
        self.query_count = 0

    # -- parameter helpers -------------------------------------------------

    def _window_values(self, window_start: str, window_end: str) -> Dict[str, Any]:
        return {
            "window_start": window_start,
            "window_end": window_end,
            "formal_scope": self.spec.formal_scope_value,
        }

    @staticmethod
    def _day_bounds(window_start: str, window_end: str) -> tuple[str, str]:
        return window_start[:10], window_end[:10]

    # -- summary -----------------------------------------------------------

    async def fetch_order_summary(
        self, window_start: str, window_end: str
    ) -> OrderSummary:
        values = self._window_values(window_start, window_end)
        values["total_marker"] = TOTAL_MARKER
        rows = await self.database.fetch_all(self.queries.order_summary_sql(), values)
        self.query_count += 1

        per_team: Dict[str, int] = {}
        total_orders = 0
        snapshot_max_rid = 0
        for row in rows:
            code = row["team_code"]
            count = int(row["order_count"])
            max_rid = int(row["max_rid"] or 0)
            if code == TOTAL_MARKER:
                total_orders = count
                snapshot_max_rid = max(snapshot_max_rid, max_rid)
            else:
                per_team[code] = count
                snapshot_max_rid = max(snapshot_max_rid, max_rid)
        if total_orders == 0:
            total_orders = sum(per_team.values())
        return OrderSummary(
            per_team=per_team,
            total_orders=total_orders,
            snapshot_max_rid=snapshot_max_rid,
        )

    # -- full report -------------------------------------------------------

    async def build_report(
        self,
        window_start: str,
        window_end: str,
        *,
        generated_at: Optional[str] = None,
    ) -> SettlementReport:
        """Build the formal settlement report for the fixed window."""

        summary = await self.fetch_order_summary(window_start, window_end)
        day_start, day_end = self._day_bounds(window_start, window_end)
        status_values = self._window_values(window_start, window_end)
        status_values["day_start"] = day_start
        status_values["day_end"] = day_end
        status_rows = await self.database.fetch_all(
            self.queries.team_status_sql(), status_values
        )
        self.query_count += 1

        teams: List[TeamSettlement] = []
        seen: set[str] = set()
        for row in status_rows:
            code = row["team_code"]
            seen.add(code)
            scope_status = row["scope_status"] or self.spec.formal_scope_value
            in_round = int(row["in_round"] or 0)
            coverage_count = int(row["coverage_count"] or 0)
            coverage_status = row["coverage_status"]
            attendance_rows = int(row["has_attendance_rows"] or 0)
            attendance_sum = int(row["attendance_count"] or 0)
            order_count = summary.count_for(code)
            pending_count = int(row["pending_order_count"] or 0)

            is_pending_scope = (
                scope_status == self.spec.pending_scope_value or in_round != 1
            )
            if is_pending_scope:
                # Unconfirmed inclusion: coverage may exist ("覆盖待核"), but
                # attendance must stay unknown instead of being flattened to 0.
                team = TeamSettlement(
                    code=code,
                    name=row["team_name"],
                    order_count=order_count,
                    attendance_count=None,
                    status=TeamStatus.PENDING_REVIEW,
                    coverage=coverage_count > 0,
                    coverage_status=coverage_status,
                    scope_status=scope_status,
                    pending_order_count=pending_count,
                    note="覆盖待核：D 是否纳入本轮尚未确认，出勤不作零值结论",
                )
            elif coverage_count > 0 and attendance_rows == 0 and attendance_sum == 0:
                team = TeamSettlement(
                    code=code,
                    name=row["team_name"],
                    order_count=order_count,
                    attendance_count=0,
                    status=TeamStatus.CONFIRMED_ZERO,
                    coverage=True,
                    coverage_status=coverage_status,
                    scope_status=scope_status,
                    note="已覆盖且确认无出勤",
                )
            else:
                team = TeamSettlement(
                    code=code,
                    name=row["team_name"],
                    order_count=order_count,
                    attendance_count=attendance_sum,
                    status=TeamStatus.CONFIRMED,
                    coverage=coverage_count > 0,
                    coverage_status=coverage_status,
                    scope_status=scope_status,
                )
            teams.append(team)

        # Teams that only appear on work orders (no teams table row) are still
        # reported as confirmed facts.
        for code, count in summary.per_team.items():
            if code in seen:
                continue
            teams.append(
                TeamSettlement(
                    code=code,
                    order_count=count,
                    attendance_count=0,
                    status=TeamStatus.CONFIRMED,
                )
            )

        teams.sort(key=lambda team: team.code)

        confirmed_zero = [
            team.code for team in teams if team.status is TeamStatus.CONFIRMED_ZERO
        ]
        pending_review = [
            team.code for team in teams if team.status is TeamStatus.PENDING_REVIEW
        ]
        confirmed_attendance = [
            team.attendance_count
            for team in teams
            if team.status is TeamStatus.CONFIRMED and team.attendance_count is not None
        ]
        total_attendance: Optional[int] = (
            sum(confirmed_attendance) if confirmed_attendance else 0
        )

        return SettlementReport(
            window_start=window_start,
            window_end=window_end,
            teams=teams,
            total_orders=summary.total_orders,
            total_attendance=total_attendance,
            confirmed_zero_codes=confirmed_zero,
            pending_review_codes=pending_review,
            snapshot_max_rid=summary.snapshot_max_rid,
            generated_at=generated_at or _now_iso(),
        )

    # -- pager -------------------------------------------------------------

    def pager(
        self,
        window_start: str,
        window_end: str,
        page_size: Optional[int] = None,
    ) -> SettlementPager:
        return SettlementPager(
            service=self,
            window_start=window_start,
            window_end=window_end,
            page_size=max(1, int(page_size or self.default_page_size)),
        )

    async def _execute_page_query(
        self, sql: str, values: Dict[str, Any]
    ) -> List[WorkOrderFact]:
        rows = await self.database.fetch_all(sql, values)
        self.query_count += 1
        return [
            WorkOrderFact(
                rid=int(row["rid"]),
                order_no=str(row["order_no"]),
                team_code=str(row["team_code"]),
                occurred_at=str(row["occurred_at"]),
            )
            for row in rows
        ]

    async def _first_page_for(self, pager: SettlementPager) -> Page:
        pager.page_index = 0
        values = self._window_values(pager.window_start, pager.window_end)
        # Fetch one extra row so a full final page is not mistaken for a
        # further page (and vice versa) without spending another query.
        values["page_size"] = pager.page_size + 1
        raw_items = await self._execute_page_query(
            self.queries.first_page_sql(), values
        )
        has_next = len(raw_items) > pager.page_size
        items = raw_items[: pager.page_size]

        # The summary query establishes the stable snapshot watermark and the
        # per-team totals that travel with the first page.  This is the second
        # and final query of the first load.
        summary = await self.fetch_order_summary(pager.window_start, pager.window_end)
        pager.summary = summary
        pager.snapshot_max_rid = summary.snapshot_max_rid

        return self._build_page(pager, items, has_next=has_next, summary=summary)

    async def _next_page_for(
        self, pager: SettlementPager, cursor: Optional[Cursor]
    ) -> Page:
        if cursor is None:
            raise ValueError("A non-empty cursor is required for the next page")
        pager.page_index += 1
        values = self._window_values(pager.window_start, pager.window_end)
        values.update(
            {
                "page_size": pager.page_size + 1,
                "snapshot_max_rid": pager.snapshot_max_rid,
                "cursor_ts": cursor.occurred_at,
                "cursor_no": cursor.order_no,
                "cursor_rid": cursor.rid,
            }
        )
        raw_items = await self._execute_page_query(self.queries.next_page_sql(), values)
        has_next = len(raw_items) > pager.page_size
        items = raw_items[: pager.page_size]
        return self._build_page(pager, items, has_next=has_next, summary=None)

    def _build_page(
        self,
        pager: SettlementPager,
        items: List[WorkOrderFact],
        *,
        has_next: bool,
        summary: Optional[OrderSummary],
    ) -> Page:
        last = items[-1] if items else pager._last_cursor
        cursor = (
            Cursor(occurred_at=last.occurred_at, order_no=last.order_no, rid=last.rid)
            if isinstance(last, WorkOrderFact)
            else last
        )
        if cursor is not None:
            pager._last_cursor = cursor
        if not has_next:
            pager._finished = True
        return Page(
            items=items,
            page_index=pager.page_index,
            page_size=pager.page_size,
            cursor=cursor,
            has_next=has_next,
            snapshot_max_rid=pager.snapshot_max_rid,
            summary=summary,
            query_count=self.query_count,
        )

    async def first_page(
        self, window_start: str, window_end: str, page_size: Optional[int] = None
    ) -> Page:
        pager = self.pager(window_start, window_end, page_size)
        return await pager.first_page()

    async def paginate_all_facts(
        self, window_start: str, window_end: str, page_size: int = 1
    ) -> List[WorkOrderFact]:
        pager = self.pager(window_start, window_end, page_size)
        return await pager.all_facts()


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


# ---------------------------------------------------------------------------
# Module-level convenience API
# ---------------------------------------------------------------------------


async def build_daily_settlement(
    database: Database,
    window_start: str,
    window_end: str,
    spec: Optional[TableSpec] = None,
    *,
    formal_scope_only: bool = True,
) -> SettlementReport:
    """Convenience wrapper around :meth:`SettlementService.build_report`."""

    service = SettlementService(
        database, spec=spec, formal_scope_only=formal_scope_only
    )
    return await service.build_report(window_start, window_end)


async def get_daily_settlement(
    database: Database,
    window_start: str,
    window_end: str,
    spec: Optional[TableSpec] = None,
) -> SettlementReport:
    return await build_daily_settlement(database, window_start, window_end, spec)


async def paginate_work_orders(
    database: Database,
    window_start: str,
    window_end: str,
    page_size: int = 1,
    spec: Optional[TableSpec] = None,
) -> List[WorkOrderFact]:
    """Return every deduplicated work-order fact for the window via keyset pages."""

    service = SettlementService(database, spec=spec, page_size=page_size)
    return await service.paginate_all_facts(window_start, window_end, page_size)


async def fetch_first_page(
    database: Database,
    window_start: str,
    window_end: str,
    page_size: int = 1,
    spec: Optional[TableSpec] = None,
) -> Page:
    service = SettlementService(database, spec=spec, page_size=page_size)
    return await service.first_page(window_start, window_end, page_size)
