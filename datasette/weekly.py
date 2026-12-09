"""Weekly case settlement: filing, allocation and signed versions.

A weekly sign-off gives every group an ideal share of seats, a hard cap on the
seats it can really claim, and a budget for the batch. Cases can be reported to
several systems and approved for several groups, but each real case is filed
once here, is assigned to at most one group, and spends one unit of budget and
one seat.

``/-/weekly`` lists the batches. ``/-/weekly/<batch>`` previews the allocation
that would be published, and ``POST /-/weekly/<batch>/sign`` stores it as an
immutable version. ``/-/weekly/<batch>/archive`` lists the versions.
``/-/weekly/<batch>/archive/<revision>`` is the page for one version, with
``.../group/<group>`` for its drill-down and ``.../archive/<revision>.csv`` for
its CSV. All four surfaces read the stored version, so a late responsibility
vote, which is applied before the next sign-off, cannot change an earlier one.
Re-signing after cases have been claimed publishes a new version; the earlier
totals and their signed evidence stay readable.

The allocation is the pure function :func:`allocate`, so it can be exercised
without a database.
"""

from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import dataclass, field
from fractions import Fraction
from math import lcm

from datasette import hookimpl
from datasette.utils.asgi import NotFound, Response

_INFINITY = 10**18

SCHEMA_SQL = """
create table if not exists weekly_batches (
    batch text primary key,
    title text,
    budget integer not null,
    created_at text not null
);
create table if not exists weekly_groups (
    batch text not null,
    grp integer not null,
    name text,
    ideal text not null,
    cap integer not null,
    primary key (batch, grp)
);
create table if not exists weekly_filings (
    batch text not null,
    source text not null,
    filing_no text not null,
    real_no text not null,
    primary key (batch, source, filing_no)
);
create table if not exists weekly_cases (
    batch text not null,
    real_no text not null,
    priority integer not null,
    received_at text not null,
    independent_group integer,
    approved_groups text not null default '',
    late_group integer,
    late_revision integer,
    claimed_at text,
    claimed_revision integer,
    primary key (batch, real_no)
);
create table if not exists weekly_reports (
    batch text not null,
    revision integer not null,
    created_at text not null,
    signature text not null,
    body text not null,
    primary key (batch, revision)
);
"""


# ---------------------------------------------------------------------------
# Allocation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Group:
    """One group's signed ideal share and hard cap for the batch."""

    grp: int
    ideal: Fraction
    cap: int


@dataclass(frozen=True)
class Case:
    """One real case and the groups it may be assigned to."""

    real_no: str
    priority: int
    received_at: str
    independent_group: int | None
    approved_groups: tuple[int, ...]
    late_group: int | None = None

    def eligible(self, *, include_late=True):
        """The groups this case may be assigned to for the requested version.

        A late responsibility vote replaces the earlier independent and
        approved scope in a new version instead of being merged into it.
        """
        if include_late and self.late_group is not None:
            return {self.late_group}
        eligible = set()
        if self.independent_group is not None:
            eligible.add(self.independent_group)
        eligible.update(self.approved_groups)
        return eligible

    @property
    def sort_key(self):
        # Registered impact priority, first received time, then the real
        # case number, which is unique within the batch.
        return (self.priority, self.received_at, self.real_no)


@dataclass
class Allocation:
    """One published or previewed allocation."""

    groups: list[Group]
    cases: list[Case]
    budget: int
    counts: dict[int, int]
    assigned: list[tuple[Case, int]]
    deviation: Fraction
    total: int
    report: dict = field(default_factory=dict)

    def seats(self, grp):
        return self.counts.get(grp, 0)


class _Edge:
    __slots__ = ("to", "rev", "cap", "cost")

    def __init__(self, to, rev, cap, cost):
        self.to = to
        self.rev = rev
        self.cap = cap
        self.cost = cost


class _FlowGraph:
    """Adjacency-list graph with Dinitz max-flow and SPFA min-cost flow."""

    def __init__(self, nodes):
        self.nodes = nodes
        self.graph = [[] for _ in range(nodes)]

    def add(self, u, v, cap, cost=0):
        self.graph[u].append(_Edge(v, len(self.graph[v]), cap, cost))
        self.graph[v].append(_Edge(u, len(self.graph[u]) - 1, 0, -cost))

    def _levels(self, source):
        level = [-1] * self.nodes
        level[source] = 0
        queue = [source]
        for u in queue:
            for edge in self.graph[u]:
                if edge.cap > 0 and level[edge.to] < 0:
                    level[edge.to] = level[u] + 1
                    queue.append(edge.to)
        return level

    def maxflow(self, source, sink):
        total = 0
        while True:
            level = self._levels(source)
            if level[sink] < 0:
                return total
            cursor = [0] * self.nodes

            def push(u, available):
                if u == sink:
                    return available
                while cursor[u] < len(self.graph[u]):
                    edge = self.graph[u][cursor[u]]
                    if edge.cap > 0 and level[edge.to] == level[u] + 1:
                        sent = push(edge.to, min(available, edge.cap))
                        if sent:
                            edge.cap -= sent
                            self.graph[edge.to][edge.rev].cap += sent
                            return sent
                    cursor[u] += 1
                return 0

            while True:
                sent = push(source, _INFINITY)
                if not sent:
                    break
                total += sent

    def mincost(self, source, sink, wanted):
        sent = 0
        while sent < wanted:
            distance = [_INFINITY] * self.nodes
            predecessor = [-1] * self.nodes
            via = [-1] * self.nodes
            distance[source] = 0
            queue = [source]
            while queue:
                u = queue.pop(0)
                for index, edge in enumerate(self.graph[u]):
                    if edge.cap > 0 and distance[u] + edge.cost < distance[edge.to]:
                        distance[edge.to] = distance[u] + edge.cost
                        predecessor[edge.to] = u
                        via[edge.to] = index
                        queue.append(edge.to)
            if distance[sink] == _INFINITY:
                break
            amount = wanted - sent
            v = sink
            while v != source:
                amount = min(amount, self.graph[predecessor[v]][via[v]].cap)
                v = predecessor[v]
            v = sink
            while v != source:
                edge = self.graph[predecessor[v]][via[v]]
                edge.cap -= amount
                self.graph[v][edge.rev].cap += amount
                v = predecessor[v]
            sent += amount
        return sent


def _deviation(seats, ideal):
    return abs(Fraction(seats) - ideal)


def allocate(groups, cases, budget, *, include_late=True):
    """Return the allocation the weekly page publishes, or ``None``.

    The allocation holds as many cases as fit within ``budget`` and the group
    caps. Among allocations holding that many cases it has the smallest total
    absolute deviation from the ideal shares. Any remaining tie is settled by
    the case order: registered impact priority, first received time, then real
    case number. Each case is placed with one group only, so a case approved
    for several groups cannot occupy two seats or two units of budget.
    """
    groups = sorted(groups, key=lambda group: group.grp)
    if not groups or budget <= 0:
        return None
    known = {group.grp for group in groups}
    eligible = {}
    available = []
    for case in cases:
        allowed = case.eligible(include_late=include_late) & known
        if allowed:
            available.append(case)
            eligible[case.real_no] = allowed
    if not available:
        return None

    ordered = sorted(available, key=lambda case: case.sort_key)
    group_index = {group.grp: index for index, group in enumerate(groups)}
    base = 2
    group_base = base + len(ordered)
    budget_node = group_base + len(groups)
    sink = budget_node + 1

    # First find how many cases fit: that is the only thing the budget and
    # the group caps constrain, so a plain max-flow answers it.
    probe = _FlowGraph(sink + 1)
    for index, case in enumerate(ordered):
        probe.add(0, base + index, 1, 0)
        for grp in eligible[case.real_no]:
            probe.add(base + index, group_base + group_index[grp], 1, 0)
    for index, group in enumerate(groups):
        probe.add(group_base + index, budget_node, group.cap, 0)
    probe.add(budget_node, sink, budget, 0)
    largest = probe.maxflow(0, sink)
    if largest == 0:
        return None

    denominator = 1
    for group in groups:
        denominator = lcm(denominator, group.ideal.denominator)
    # The deviation is minimised first: the surcharges below can only decide
    # between allocations that are equally close to the ideal shares.
    scale = 2 * len(ordered) * len(ordered) * (len(groups) + 1) + 1

    # Give earlier cases in the tie order a lower surcharge; the sum of the
    # surcharges is then smallest when the earliest cases are kept. Each
    # group's surcharge (its index) is also kept below the deviation scale.
    rank = {case.real_no: index for index, case in enumerate(ordered)}
    network = _FlowGraph(sink + 1)
    for index, case in enumerate(ordered):
        network.add(0, base + index, 1, rank[case.real_no] * (len(groups) + 1))
        for grp in eligible[case.real_no]:
            network.add(base + index, group_base + group_index[grp], 1, group_index[grp])
    for index, group in enumerate(groups):
        previous = _deviation(0, group.ideal)
        for seats in range(1, group.cap + 1):
            current = _deviation(seats, group.ideal)
            marginal = (current - previous) * denominator
            assert marginal.denominator == 1
            network.add(group_base + index, budget_node, 1, int(marginal) * scale)
            previous = current
    network.add(budget_node, sink, budget)
    if network.mincost(0, sink, largest) != largest:
        return None

    counts = {group.grp: 0 for group in groups}
    assigned = []
    for index, case in enumerate(ordered):
        for edge in network.graph[base + index]:
            if group_base <= edge.to < group_base + len(groups) and edge.cap == 0:
                grp = groups[edge.to - group_base].grp
                counts[grp] += 1
                assigned.append((case, grp))
                break
    assigned.sort(key=lambda pair: pair[0].sort_key)
    total = sum(counts.values())
    deviation = sum(_deviation(counts[group.grp], group.ideal) for group in groups)
    return Allocation(
        groups=groups,
        cases=ordered,
        budget=budget,
        counts=counts,
        assigned=assigned,
        deviation=deviation,
        total=total,
        report=_report(groups, counts, assigned, budget, total, deviation),
    )


def _fraction_json(value):
    return value.numerator if value.denominator == 1 else float(value)


def _report(groups, counts, assigned, budget, total, deviation):
    return {
        "budget": budget,
        "total": total,
        "deviation": _fraction_json(deviation),
        "groups": [
            {
                "group": group.grp,
                "ideal": _fraction_json(group.ideal),
                "cap": group.cap,
                "seats": counts.get(group.grp, 0),
                "cases": [case.real_no for case, grp in assigned if grp == group.grp],
            }
            for group in groups
        ],
        "cases": [
            {
                "real_no": case.real_no,
                "group": grp,
                "priority": case.priority,
                "received_at": case.received_at,
            }
            for case, grp in assigned
        ],
    }


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


def _internal(datasette):
    return datasette.get_internal_database()


async def ensure_schema(datasette):
    if getattr(datasette, "_weekly_schema_ready", False):
        return
    await _internal(datasette).execute_write_script(SCHEMA_SQL)
    datasette._weekly_schema_ready = True


async def _rows(datasette, sql, params=None):
    return list((await _internal(datasette).execute(sql, params or {})).rows)


def _approved(text):
    return tuple(int(part) for part in re.split(r"[,\s]+", text or "") if part)


def _case_from_row(row):
    return Case(
        real_no=row["real_no"],
        priority=int(row["priority"]),
        received_at=row["received_at"],
        independent_group=(
            int(row["independent_group"])
            if row["independent_group"] is not None
            else None
        ),
        approved_groups=_approved(row["approved_groups"]),
        late_group=int(row["late_group"]) if row["late_group"] is not None else None,
    )


async def upsert_batch(datasette, batch, title, budget, created_at, groups):
    """Create or replace a batch's header and groups.

    Intended for tests and setup scripts; the web pages only read batches.
    """
    await ensure_schema(datasette)
    db = _internal(datasette)
    await db.execute_write(
        "insert or replace into weekly_batches (batch, title, budget, created_at) "
        "values (:batch, :title, :budget, :created_at)",
        {
            "batch": batch,
            "title": title,
            "budget": int(budget),
            "created_at": created_at,
        },
    )
    await db.execute_write(
        "delete from weekly_groups where batch = :batch", {"batch": batch}
    )
    for group in groups:
        await db.execute_write(
            "insert into weekly_groups (batch, grp, name, ideal, cap) "
            "values (:batch, :grp, :name, :ideal, :cap)",
            {
                "batch": batch,
                "grp": int(group["grp"]),
                "name": group.get("name"),
                "ideal": str(group["ideal"]),
                "cap": int(group["cap"]),
            },
        )


async def file_case(
    datasette,
    batch,
    real_no,
    priority,
    received_at,
    *,
    independent_group=None,
    approved_groups=(),
    filings=(),
):
    """File one real case, recording every source that reported it.

    ``filings`` is a sequence of ``(source, filing_no)`` pairs. Reporting the
    same real case again through another source records the filing without
    creating a second case.
    """
    await ensure_schema(datasette)
    db = _internal(datasette)
    await db.execute_write(
        "insert into weekly_cases (batch, real_no, priority, received_at, "
        "independent_group, approved_groups) values (:batch, :real_no, :priority, "
        ":received_at, :independent_group, :approved_groups) "
        "on conflict (batch, real_no) do nothing",
        {
            "batch": batch,
            "real_no": real_no,
            "priority": int(priority),
            "received_at": received_at,
            "independent_group": independent_group,
            "approved_groups": ",".join(str(grp) for grp in approved_groups),
        },
    )
    for source, filing_no in filings:
        await db.execute_write(
            "insert or replace into weekly_filings (batch, source, filing_no, real_no) "
            "values (:batch, :source, :filing_no, :real_no)",
            {
                "batch": batch,
                "source": source,
                "filing_no": filing_no,
                "real_no": real_no,
            },
        )
    return real_no


async def load_batch(datasette, batch):
    rows = await _rows(
        datasette,
        "select batch, title, budget, created_at from weekly_batches "
        "where batch = :batch",
        {"batch": batch},
    )
    if not rows:
        return None
    header = rows[0]
    group_rows = await _rows(
        datasette,
        "select grp, name, ideal, cap from weekly_groups "
        "where batch = :batch order by grp",
        {"batch": batch},
    )
    groups = [
        Group(int(row["grp"]), Fraction(str(row["ideal"])), int(row["cap"]))
        for row in group_rows
    ]
    case_rows = await _rows(
        datasette,
        "select real_no, priority, received_at, independent_group, "
        "approved_groups, late_group, claimed_at from weekly_cases "
        "where batch = :batch order by real_no",
        {"batch": batch},
    )
    cases = [_case_from_row(row) for row in case_rows]
    claims = {row["real_no"]: row["claimed_at"] for row in case_rows}
    filing_rows = await _rows(
        datasette,
        "select source, filing_no, real_no from weekly_filings "
        "where batch = :batch order by source, filing_no",
        {"batch": batch},
    )
    filings = {}
    for row in filing_rows:
        filings.setdefault(row["real_no"], []).append(row["source"])
    return {
        "batch": header["batch"],
        "title": header["title"],
        "budget": int(header["budget"]),
        "created_at": header["created_at"],
        "groups": groups,
        "cases": cases,
        "claims": claims,
        "filings": filings,
    }


def preview(batch, *, include_late=True):
    """The allocation a new sign-off would publish for this batch."""
    unclaimed = [
        case for case in batch["cases"] if batch["claims"].get(case.real_no) is None
    ]
    return allocate(
        batch["groups"], unclaimed, batch["budget"], include_late=include_late
    )


async def latest_revision(datasette, batch):
    rows = await _rows(
        datasette,
        "select max(revision) as revision from weekly_reports where batch = :batch",
        {"batch": batch},
    )
    return rows[0]["revision"]


async def load_revision(datasette, batch, revision=None):
    if revision is None:
        revision = await latest_revision(datasette, batch)
    if revision is None:
        return None
    rows = await _rows(
        datasette,
        "select revision, created_at, signature, body from weekly_reports "
        "where batch = :batch and revision = :revision",
        {"batch": batch, "revision": revision},
    )
    if not rows:
        return None
    row = rows[0]
    return {
        "revision": int(row["revision"]),
        "created_at": row["created_at"],
        "signature": row["signature"],
        "report": json.loads(row["body"]),
    }


async def _next_revision(datasette, batch):
    rows = await _rows(
        datasette,
        "select coalesce(max(revision), 0) as revision from weekly_reports "
        "where batch = :batch",
        {"batch": batch},
    )
    return int(rows[0]["revision"]) + 1


async def sign_off(datasette, batch):
    """Store the current allocation as the next immutable signed version."""
    await ensure_schema(datasette)
    loaded = await load_batch(datasette, batch)
    if loaded is None:
        raise NotFound(batch)
    allocation = preview(loaded)
    if allocation is None:
        return None
    revision = await _next_revision(datasette, batch)
    report = dict(allocation.report)
    report["batch"] = batch
    report["revision"] = revision
    report["title"] = loaded["title"]
    report["created_at"] = loaded["created_at"]
    report["claimed"] = sorted(
        real_no for real_no, claimed_at in loaded["claims"].items() if claimed_at
    )
    body = json.dumps(report, sort_keys=True, ensure_ascii=False)
    signature = datasette.sign(report, "weekly")
    await _internal(datasette).execute_write(
        "insert into weekly_reports (batch, revision, created_at, signature, body) "
        "values (:batch, :revision, :created_at, :signature, :body)",
        {
            "batch": batch,
            "revision": revision,
            "created_at": loaded["created_at"],
            "signature": signature,
            "body": body,
        },
    )
    return await load_revision(datasette, batch, revision)


async def record_late_vote(datasette, batch, real_no, group):
    """File a late responsibility vote and publish it as a new version.

    The case row takes the new responsibility, and a new signed version is
    stored. Earlier versions keep the body they were signed with, so their
    page, header, drill-down and CSV stay on the old scope.
    """
    await ensure_schema(datasette)
    loaded = await load_batch(datasette, batch)
    if loaded is None or not any(case.real_no == real_no for case in loaded["cases"]):
        raise NotFound(f"{batch}/{real_no}")
    revision = await _next_revision(datasette, batch)
    await _internal(datasette).execute_write(
        "update weekly_cases set late_group = :grp, late_revision = :revision "
        "where batch = :batch and real_no = :real_no",
        {"batch": batch, "grp": int(group), "revision": revision, "real_no": real_no},
    )
    return await sign_off(datasette, batch)


async def claim_case(datasette, batch, real_no):
    """Record that a case has been taken, so it is not offered again."""
    await ensure_schema(datasette)
    loaded = await load_batch(datasette, batch)
    if loaded is None or not any(case.real_no == real_no for case in loaded["cases"]):
        raise NotFound(f"{batch}/{real_no}")
    revision = await latest_revision(datasette, batch)
    await _internal(datasette).execute_write(
        "update weekly_cases set claimed_at = :claimed_at, claimed_revision = :revision "
        "where batch = :batch and real_no = :real_no",
        {
            "batch": batch,
            "real_no": real_no,
            "claimed_at": loaded["created_at"],
            "revision": revision,
        },
    )
    return real_no


async def archive_versions(datasette, batch, start=None):
    rows = await _rows(
        datasette,
        "select revision, created_at, signature, body from weekly_reports "
        "where batch = :batch order by revision",
        {"batch": batch},
    )
    versions = []
    for row in rows:
        report = json.loads(row["body"])
        versions.append(
            {
                "revision": int(row["revision"]),
                "created_at": row["created_at"],
                "signature": row["signature"],
                "total": report["total"],
                "deviation": report["deviation"],
                "budget": report["budget"],
                "claimed": len(report.get("claimed") or []),
            }
        )
    if start is not None:
        versions = [version for version in versions if version["revision"] >= start]
    return versions


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------

CSV_COLUMNS = [
    "batch",
    "revision",
    "real_no",
    "group",
    "priority",
    "received_at",
]


def report_csv(report, group=None):
    """Render a signed report as CSV, optionally for one group.

    The columns and the revision come from the signed report itself, so a
    drill-down or export of an old version uses the same version it displays.
    """
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(CSV_COLUMNS)
    for case in report["cases"]:
        if group is not None and case["group"] != group:
            continue
        writer.writerow(
            [
                report.get("batch", ""),
                report.get("revision", ""),
                case["real_no"],
                case["group"],
                case["priority"],
                case["received_at"],
            ]
        )
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------


def _summary(loaded, allocation):
    return {
        "batch": loaded["batch"],
        "title": loaded["title"],
        "budget": loaded["budget"],
        "groups": len(loaded["groups"]),
        "cases": len(loaded["cases"]),
        "claimed": sum(1 for value in loaded["claims"].values() if value),
        "total": allocation.total if allocation else 0,
    }


def format_number(value):
    """Render a seat count or deviation without binary float noise."""
    if isinstance(value, Fraction):
        value = float(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        text = f"{value:.6f}".rstrip("0").rstrip(".")
        return text or "0"
    return str(value)


def _static_context():
    return {"format_ideal": _format_ideal, "format_number": format_number}


async def weekly_index(request, datasette):
    await datasette.ensure_permission(action="view-instance", actor=request.actor)
    await ensure_schema(datasette)
    rows = await _rows(datasette, "select batch from weekly_batches order by batch")
    batches = []
    for row in rows:
        loaded = await load_batch(datasette, row["batch"])
        batches.append(
            {
                **_summary(loaded, preview(loaded)),
                "latest_revision": await latest_revision(datasette, row["batch"]),
            }
        )
    return Response.html(
        await datasette.render_template(
            "weekly_index.html",
            {"batches": batches, **_static_context()},
            request=request,
            view_name="weekly",
        )
    )


async def weekly_batch(request, datasette):
    await datasette.ensure_permission(action="view-instance", actor=request.actor)
    await ensure_schema(datasette)
    batch = request.url_vars["batch"]
    loaded = await load_batch(datasette, batch)
    if loaded is None:
        raise NotFound(batch)
    allocation = preview(loaded)
    return Response.html(
        await datasette.render_template(
            "weekly_batch.html",
            {
                "summary": _summary(loaded, allocation),
                "allocation": allocation,
                "filings": loaded["filings"],
                "claimed": sorted(
                    real_no for real_no, at in loaded["claims"].items() if at
                ),
                "latest_revision": await latest_revision(datasette, batch),
                **_static_context(),
            },
            request=request,
            view_name="weekly",
        )
    )


async def weekly_batch_json(request, datasette):
    await datasette.ensure_permission(action="view-instance", actor=request.actor)
    await ensure_schema(datasette)
    batch = request.url_vars["batch"]
    loaded = await load_batch(datasette, batch)
    if loaded is None:
        raise NotFound(batch)
    allocation = preview(loaded)
    return Response.json(
        {
            "batch": batch,
            "budget": loaded["budget"],
            "allocation": allocation.report if allocation else None,
            "filings": {
                real_no: len(sources)
                for real_no, sources in loaded["filings"].items()
            },
            "claimed": sorted(
                real_no for real_no, at in loaded["claims"].items() if at
            ),
            "latest_revision": await latest_revision(datasette, batch),
        }
    )


async def weekly_sign(request, datasette):
    await datasette.ensure_permission(action="view-instance", actor=request.actor)
    if request.method != "POST":
        raise NotFound("Signing requires POST")
    signed = await sign_off(datasette, request.url_vars["batch"])
    if signed is None:
        return Response.json(
            {"ok": False, "error": "no allocation within budget"}, status=400
        )
    return Response.json({"ok": True, **signed})


async def weekly_claim(request, datasette):
    await datasette.ensure_permission(action="view-instance", actor=request.actor)
    if request.method != "POST":
        raise NotFound("Claiming requires POST")
    real_no = await claim_case(
        datasette, request.url_vars["batch"], request.url_vars["real_no"]
    )
    return Response.json({"ok": True, "real_no": real_no})


async def weekly_late_vote(request, datasette):
    await datasette.ensure_permission(action="view-instance", actor=request.actor)
    if request.method != "POST":
        raise NotFound("Late votes require POST")
    payload = await request.json()
    signed = await record_late_vote(
        datasette,
        request.url_vars["batch"],
        payload["real_no"],
        int(payload["group"]),
    )
    if signed is None:
        return Response.json(
            {"ok": False, "error": "no allocation within budget"}, status=400
        )
    return Response.json({"ok": True, **signed})


async def weekly_archive(request, datasette):
    await datasette.ensure_permission(action="view-instance", actor=request.actor)
    await ensure_schema(datasette)
    batch = request.url_vars["batch"]
    loaded = await load_batch(datasette, batch)
    if loaded is None:
        raise NotFound(batch)
    start = request.args.get("start")
    start = int(start) if start and start.isdigit() else None
    versions = await archive_versions(datasette, batch, start)
    return Response.html(
        await datasette.render_template(
            "weekly_archive.html",
            {
                "summary": _summary(loaded, preview(loaded)),
                "versions": versions,
                "start": start,
                **_static_context(),
            },
            request=request,
            view_name="weekly",
        )
    )


async def weekly_signed(request, datasette):
    await datasette.ensure_permission(action="view-instance", actor=request.actor)
    await ensure_schema(datasette)
    batch = request.url_vars["batch"]
    if "revision" in request.url_vars:
        revision = int(request.url_vars["revision"])
    else:
        value = request.args.get("revision")
        revision = int(value) if value and value.isdigit() else None
    signed = await load_revision(datasette, batch, revision)
    if signed is None:
        raise NotFound(batch)
    return Response.html(
        await datasette.render_template(
            "weekly_signed.html",
            {"batch": batch, "signed": signed, **_static_context()},
            request=request,
            view_name="weekly",
        )
    )


async def weekly_group(request, datasette):
    await datasette.ensure_permission(action="view-instance", actor=request.actor)
    await ensure_schema(datasette)
    batch = request.url_vars["batch"]
    group = int(request.url_vars["group"])
    if "revision" in request.url_vars:
        revision = int(request.url_vars["revision"])
    else:
        value = request.args.get("revision")
        revision = int(value) if value and value.isdigit() else None
    signed = await load_revision(datasette, batch, revision)
    if signed is None:
        raise NotFound(batch)
    report = signed["report"]
    cases = [case for case in report["cases"] if case["group"] == group]
    return Response.html(
        await datasette.render_template(
            "weekly_group.html",
            {
                "batch": batch,
                "group": group,
                "signed": signed,
                "report": report,
                "cases": cases,
                **_static_context(),
            },
            request=request,
            view_name="weekly",
        )
    )


async def weekly_csv(request, datasette):
    await datasette.ensure_permission(action="view-instance", actor=request.actor)
    await ensure_schema(datasette)
    batch = request.url_vars["batch"]
    if "revision" in request.url_vars:
        revision = int(request.url_vars["revision"])
    else:
        value = request.args.get("revision")
        revision = int(value) if value and value.isdigit() else None
    group = request.args.get("group")
    group = int(group) if group and group.lstrip("-").isdigit() else None
    signed = await load_revision(datasette, batch, revision)
    if signed is None:
        raise NotFound(batch)
    headers = {
        "content-disposition": (
            f'attachment; filename="{batch}-r{signed["revision"]}.csv"'
        )
    }
    return Response(
        report_csv(signed["report"], group),
        headers=headers,
        content_type="text/csv; charset=utf-8",
    )


async def weekly_archive_json(request, datasette):
    await datasette.ensure_permission(action="view-instance", actor=request.actor)
    await ensure_schema(datasette)
    batch = request.url_vars["batch"]
    versions = await archive_versions(datasette, batch)
    return Response.json({"batch": batch, "versions": versions})


def _format_ideal(value):
    return value.numerator if value.denominator == 1 else float(value)


@hookimpl
def register_routes():
    return [
        # The specific patterns must come before the catch-alls, since the
        # router takes the first match.
        (r"^/-/weekly$", weekly_index),
        (r"^/-/weekly/(?P<batch>[^/]+)\.json$", weekly_batch_json),
        (r"^/-/weekly/(?P<batch>[^/]+)/sign$", weekly_sign),
        (r"^/-/weekly/(?P<batch>[^/]+)/claim/(?P<real_no>[^/]+)$", weekly_claim),
        (r"^/-/weekly/(?P<batch>[^/]+)/late-vote$", weekly_late_vote),
        (r"^/-/weekly/(?P<batch>[^/]+)/archive$", weekly_archive),
        (r"^/-/weekly/(?P<batch>[^/]+)/archive\.json$", weekly_archive_json),
        (
            r"^/-/weekly/(?P<batch>[^/]+)/archive/(?P<revision>\d+)\.csv$",
            weekly_csv,
        ),
        (
            r"^/-/weekly/(?P<batch>[^/]+)/archive/(?P<revision>\d+)"
            r"/group/(?P<group>-?\d+)$",
            weekly_group,
        ),
        (r"^/-/weekly/(?P<batch>[^/]+)/archive/(?P<revision>\d+)$", weekly_signed),
        (r"^/-/weekly/(?P<batch>[^/]+)/signed\.csv$", weekly_csv),
        (r"^/-/weekly/(?P<batch>[^/]+)/signed$", weekly_signed),
        (r"^/-/weekly/(?P<batch>[^/]+)/group/(?P<group>-?\d+)$", weekly_group),
        (r"^/-/weekly/(?P<batch>[^/]+)$", weekly_batch),
    ]

