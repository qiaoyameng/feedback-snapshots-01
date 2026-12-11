"""SQLite-backed versioned warehouse reporting service.

The service is intentionally synchronous and dependency-free so the whole
scenario can be reproduced with the standard library. Every read used to build
or query a report is explicit about its scope; the ``ReadMeter`` records the
source rows that actually reach the reporting process.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .schema import create_schema

P = "P"
Q = "Q"
UNATTRIBUTED = "unattributed"
EAST_PLANT = "东厂"
ASSIGNED = "assigned"
PENDING = "pending"
DRAFT = "draft"
PUBLISHED = "published"


class ReportingError(Exception):
    """Base class for reporting errors."""


class NotFound(ReportingError):
    """The requested record does not exist."""


class AlreadyPublished(ReportingError):
    """A report version is already published and cannot be modified."""


class AlreadyClarified(ReportingError):
    """The pending receipt has already been clarified exactly once."""


class ReportAborted(ReportingError):
    """Injected abort used to exercise publication recovery."""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _load_json(value: str | None, default: Any) -> Any:
    if not value:
        return default
    return json.loads(value)


def connect(path: str | Path, *, init: bool = True) -> sqlite3.Connection:
    """Open a connection with the settings used by the reporting service."""

    conn = sqlite3.connect(str(path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    if str(path) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
    if init:
        create_schema(conn)
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """Run a block atomically, nesting with savepoints when already in a transaction."""

    if conn.in_transaction:
        savepoint = f"vr_{uuid.uuid4().hex}"
        conn.execute(f"SAVEPOINT {savepoint}")
        try:
            yield
        except Exception:
            conn.execute(f"ROLLBACK TO {savepoint}")
            conn.execute(f"RELEASE {savepoint}")
            raise
        else:
            conn.execute(f"RELEASE {savepoint}")
        return

    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except Exception:
        conn.rollback()
        raise
    else:
        conn.commit()


@dataclass
class ReadMeter:
    """Evidence of which rows a reporting operation actually materialized.

    ``source_*`` covers report construction from receipt evidence;
    ``report_*`` covers reads of an already published snapshot; ``tag_rows``
    covers the separate tag-source lookup used to verify labels.
    """

    source_sql: list[str] = field(default_factory=list)
    source_receipt_ids: list[int] = field(default_factory=list)
    report_sql: list[str] = field(default_factory=list)
    report_receipt_ids: list[int] = field(default_factory=list)
    tag_sql: list[str] = field(default_factory=list)
    tag_rows: int = 0
    version_rows: int = 0

    @property
    def source_rows(self) -> int:
        return len(self.source_receipt_ids)

    @property
    def report_rows(self) -> int:
        return len(self.report_receipt_ids)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_rows": self.source_rows,
            "source_receipt_ids": sorted(self.source_receipt_ids),
            "source_sql": self.source_sql,
            "report_rows": self.report_rows,
            "report_receipt_ids": sorted(self.report_receipt_ids),
            "report_sql": self.report_sql,
            "tag_rows": self.tag_rows,
            "tag_sql": self.tag_sql,
            "version_rows": self.version_rows,
        }


def _row_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def _park(conn: sqlite3.Connection, code: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM park WHERE code = ?", (code,)).fetchone()
    if row is None:
        raise NotFound(f"park {code!r} not found")
    return row


def _warehouse(conn: sqlite3.Connection, park_id: int, code: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM sub_warehouse WHERE park_id = ? AND code = ?", (park_id, code)
    ).fetchone()
    if row is None:
        raise NotFound(f"warehouse {code!r} not found in park {park_id}")
    return row


def _batch(conn: sqlite3.Connection, code: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM delivery_batch WHERE code = ?", (code,)).fetchone()
    if row is None:
        raise NotFound(f"batch {code!r} not found")
    return row


# ---------------------------------------------------------------------------
# Seed data for the scenario
# ---------------------------------------------------------------------------


def seed_domain(conn: sqlite3.Connection, *, now: str | None = None) -> dict[str, dict[str, int]]:
    """Create the two parks, warehouses, batches, receipts, tags and rosters."""

    at = now or utcnow()
    with transaction(conn):
        p = conn.execute(
            "INSERT INTO park (code, display_name) VALUES (?, ?)", (P, EAST_PLANT)
        ).lastrowid
        q = conn.execute(
            "INSERT INTO park (code, display_name) VALUES (?, ?)", (Q, EAST_PLANT)
        ).lastrowid
        a = conn.execute(
            "INSERT INTO sub_warehouse (park_id, code, display_name) VALUES (?, ?, ?)",
            (p, "A", "P/A"),
        ).lastrowid
        b = conn.execute(
            "INSERT INTO sub_warehouse (park_id, code, display_name) VALUES (?, ?, ?)",
            (p, "B", "P/B"),
        ).lastrowid
        c = conn.execute(
            "INSERT INTO sub_warehouse (park_id, code, display_name) VALUES (?, ?, ?)",
            (q, "C", "Q/C"),
        ).lastrowid

        p_batch = conn.execute(
            "INSERT INTO delivery_batch (code, label, park_id, declared_qty, supplied_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ("P-001", EAST_PLANT, p, 12, "2026-12-10T00:30:00.000000Z"),
        ).lastrowid
        q_batch = conn.execute(
            "INSERT INTO delivery_batch (code, label, park_id, declared_qty, supplied_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ("Q-001", EAST_PLANT, q, 7, "2026-12-10T00:40:00.000000Z"),
        ).lastrowid
        u_batch = conn.execute(
            "INSERT INTO delivery_batch (code, label, park_id, declared_qty, supplied_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ("U-005", EAST_PLANT, None, 5, "2026-12-10T00:50:00.000000Z"),
        ).lastrowid

        p_a = conn.execute(
            "INSERT INTO receipt_line "
            "(batch_id, park_id, candidate_park_id, warehouse_id, candidate_warehouse_id, "
            " quantity, received_at, status, source_ref, note) "
            "VALUES (?, ?, NULL, ?, NULL, 4, ?, 'assigned', 'RCV-P-A-001', "
            "'batch P line to A')",
            (p_batch, p, a, "2026-12-10T01:00:00.000000Z"),
        ).lastrowid
        p_b = conn.execute(
            "INSERT INTO receipt_line "
            "(batch_id, park_id, candidate_park_id, warehouse_id, candidate_warehouse_id, "
            " quantity, received_at, status, source_ref, note) "
            "VALUES (?, ?, NULL, ?, NULL, 8, ?, 'assigned', 'RCV-P-B-001', "
            "'batch P line to B')",
            (p_batch, p, b, "2026-12-10T02:00:00.000000Z"),
        ).lastrowid
        q_c = conn.execute(
            "INSERT INTO receipt_line "
            "(batch_id, park_id, candidate_park_id, warehouse_id, candidate_warehouse_id, "
            " quantity, received_at, status, source_ref, note) "
            "VALUES (?, ?, NULL, ?, NULL, 7, ?, 'assigned', 'RCV-Q-C-001', "
            "'delivery note names Q/C')",
            (q_batch, q, c, "2026-12-10T03:00:00.000000Z"),
        ).lastrowid
        u_pending = conn.execute(
            "INSERT INTO receipt_line "
            "(batch_id, park_id, candidate_park_id, warehouse_id, candidate_warehouse_id, "
            " quantity, received_at, status, source_ref, note) "
            "VALUES (?, NULL, NULL, NULL, NULL, 5, ?, 'pending', 'RCV-U-005', "
            "'receipt only says East Plant; park pending')",
            (u_batch, "2026-12-10T04:00:00.000000Z"),
        ).lastrowid

        for receipt_id, code, source in [
            (p_a, "MAT-REPORT-A", "label-source-1"),
            (p_a, "MAT-REPORT-A-ALT", "label-source-2"),
            (p_b, "MAT-REPORT-B", "label-source-1"),
            (q_c, "MAT-REPORT-C", "label-source-1"),
            (u_pending, "MAT-REPORT-U", "label-source-3"),
        ]:
            conn.execute(
                "INSERT INTO receipt_tag (receipt_id, code, source) VALUES (?, ?, ?)",
                (receipt_id, code, source),
            )

        roster_p1 = _create_roster_locked(
            conn, p, {"A": True, "B": True}, "initial roster: A and B active", at
        )
        roster_q1 = _create_roster_locked(conn, q, {"C": True}, "initial roster: C active", at)

    return {
        "park": {P: p, Q: q},
        "warehouse": {"A": a, "B": b, "C": c},
        "batch": {"P-001": p_batch, "Q-001": q_batch, "U-005": u_batch},
        "receipt": {
            "P/A": p_a,
            "P/B": p_b,
            "Q/C": q_c,
            "unattributed": u_pending,
        },
        "roster": {P: roster_p1, Q: roster_q1},
    }


def seed_unrelated(conn: sqlite3.Connection, count: int = 200_000) -> dict[str, Any]:
    """Insert unrelated incoming receipts without touching the scenario rows.

    The rows are split between P and Q legacy batches dated in 2020. A report
    scoped to the 2026 batch/date window must never read them.
    """

    if count < 0:
        raise ValueError("count must be non-negative")
    if count == 0:
        return {"inserted": 0}

    p = _park(conn, P)
    q = _park(conn, Q)
    a = _warehouse(conn, p["id"], "A")
    c = _warehouse(conn, q["id"], "C")

    with transaction(conn):
        p_legacy = conn.execute(
            "INSERT INTO delivery_batch (code, label, park_id, declared_qty, supplied_at) "
            "VALUES ('P-LEGACY', '东厂', ?, 0, '2020-01-01T00:00:00.000000Z')",
            (p["id"],),
        ).lastrowid
        q_legacy = conn.execute(
            "INSERT INTO delivery_batch (code, label, park_id, declared_qty, supplied_at) "
            "VALUES ('Q-LEGACY', '东厂', ?, 0, '2020-01-01T00:00:00.000000Z')",
            (q["id"],),
        ).lastrowid

        p_count = count // 2
        q_count = count - p_count
        sql = (
            "INSERT INTO receipt_line "
            "(batch_id, park_id, candidate_park_id, warehouse_id, candidate_warehouse_id, "
            " quantity, received_at, status, source_ref, note) "
            "VALUES (?, ?, NULL, ?, NULL, 1, ?, 'assigned', ?, 'unrelated legacy receipt')"
        )
        chunk = 5000
        for start in range(0, p_count, chunk):
            end = min(start + chunk, p_count)
            conn.executemany(
                sql,
                [
                    (
                        p_legacy,
                        p["id"],
                        a["id"],
                        "2020-01-01T00:00:00.000000Z",
                        f"LEGACY-P-{i:07d}",
                    )
                    for i in range(start, end)
                ],
            )
        for start in range(0, q_count, chunk):
            end = min(start + chunk, q_count)
            conn.executemany(
                sql,
                [
                    (
                        q_legacy,
                        q["id"],
                        c["id"],
                        "2020-01-01T00:00:00.000000Z",
                        f"LEGACY-Q-{i:07d}",
                    )
                    for i in range(start, end)
                ],
            )

    return {
        "inserted": count,
        "batches": {"P": p_legacy, "Q": q_legacy},
        "legacy_received_at": "2020-01-01T00:00:00.000000Z",
    }


# ---------------------------------------------------------------------------
# Rosters
# ---------------------------------------------------------------------------


def _create_roster_locked(
    conn: sqlite3.Connection,
    park_id: int,
    active: Mapping[str, bool],
    reason: str,
    created_at: str,
) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(number), 0) AS n FROM roster_version WHERE park_id = ?",
        (park_id,),
    ).fetchone()
    number = int(row["n"]) + 1
    roster_id = conn.execute(
        "INSERT INTO roster_version (park_id, number, reason, created_at) VALUES (?, ?, ?, ?)",
        (park_id, number, reason, created_at),
    ).lastrowid
    warehouses = conn.execute(
        "SELECT id, code FROM sub_warehouse WHERE park_id = ? ORDER BY code", (park_id,)
    ).fetchall()
    for warehouse in warehouses:
        is_active = bool(active.get(warehouse["code"], False))
        conn.execute(
            "INSERT INTO roster_member (roster_id, warehouse_id, active) VALUES (?, ?, ?)",
            (roster_id, warehouse["id"], int(is_active)),
        )
    return roster_id


def create_roster_version(
    conn: sqlite3.Connection,
    park_code: str,
    active: Mapping[str, bool],
    reason: str,
    *,
    at: str | None = None,
) -> dict[str, Any]:
    """Create an immutable roster snapshot for a park."""

    park = _park(conn, park_code)
    with transaction(conn):
        roster_id = _create_roster_locked(conn, park["id"], active, reason, at or utcnow())
        row = conn.execute("SELECT * FROM roster_version WHERE id = ?", (roster_id,)).fetchone()
        members = _roster_members(conn, roster_id)
    return {
        "id": roster_id,
        "park_code": park_code,
        "number": row["number"],
        "reason": row["reason"],
        "created_at": row["created_at"],
        "members": members,
    }


def deactivate_warehouse(
    conn: sqlite3.Connection,
    park_code: str,
    warehouse_code: str,
    *,
    reason: str | None = None,
    at: str | None = None,
) -> dict[str, Any]:
    """Create a new roster where exactly one warehouse is deactivated."""

    park = _park(conn, park_code)
    latest = _latest_roster(conn, park["id"])
    if latest is None:
        raise NotFound(f"park {park_code!r} has no roster")
    active = {
        item["warehouse_code"]: item["active"] for item in _roster_members(conn, latest["id"])
    }
    if warehouse_code not in active:
        raise NotFound(f"warehouse {warehouse_code!r} not found in park {park_code!r}")
    active[warehouse_code] = False
    return create_roster_version(
        conn,
        park_code,
        active,
        reason or f"deactivate {warehouse_code}",
        at=at,
    )


def _latest_roster(conn: sqlite3.Connection, park_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM roster_version WHERE park_id = ? ORDER BY number DESC LIMIT 1",
        (park_id,),
    ).fetchone()


def _roster_members(conn: sqlite3.Connection, roster_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT w.code, w.display_name, m.active "
        "FROM roster_member m JOIN sub_warehouse w ON w.id = m.warehouse_id "
        "WHERE m.roster_id = ? ORDER BY w.code",
        (roster_id,),
    ).fetchall()
    return [
        {
            "warehouse_code": row["code"],
            "display_name": row["display_name"],
            "active": bool(row["active"]),
        }
        for row in rows
    ]


def _active_warehouses(conn: sqlite3.Connection, roster_id: int) -> dict[int, bool]:
    rows = conn.execute(
        "SELECT warehouse_id, active FROM roster_member WHERE roster_id = ?", (roster_id,)
    ).fetchall()
    return {int(row["warehouse_id"]): bool(row["active"]) for row in rows}


# ---------------------------------------------------------------------------
# Report publication
# ---------------------------------------------------------------------------


def _next_version_number(conn: sqlite3.Connection, scope_key: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(number), 0) AS n FROM report_version WHERE scope_key = ?",
        (scope_key,),
    ).fetchone()
    return int(row["n"]) + 1


def _scope_key(park_code: str | None) -> str:
    return park_code or UNATTRIBUTED


def _set_scope_pointer(
    conn: sqlite3.Connection, scope_key: str, version_id: int | None, note: str | None = None
) -> None:
    conn.execute(
        "INSERT INTO scope_pointer (scope_key, current_version_id, updated_at, note) "
        "VALUES (?, ?, ?, ?) "
        "ON CONFLICT(scope_key) DO UPDATE SET "
        "current_version_id = excluded.current_version_id, "
        "updated_at = excluded.updated_at, note = excluded.note",
        (scope_key, version_id, utcnow(), note),
    )


def _batch_ids_for_codes(
    conn: sqlite3.Connection,
    batch_codes: Sequence[str],
    *,
    park_id: int | None = None,
    unattributed: bool = False,
) -> list[int]:
    placeholders = ",".join("?" for _ in batch_codes)
    params: list[Any] = list(batch_codes)
    sql = f"SELECT id FROM delivery_batch WHERE code IN ({placeholders})"
    if park_id is not None:
        sql += " AND (park_id = ? OR park_id IS NULL)"
        params.append(park_id)
    elif unattributed:
        sql += " AND park_id IS NULL"
    rows = conn.execute(sql, params).fetchall()
    return [int(row["id"]) for row in rows]


def _fetch_source_lines(
    conn: sqlite3.Connection,
    *,
    park_id: int | None = None,
    unattributed: bool = False,
    batch_ids: Sequence[int] | None = None,
    received_from: str | None = None,
    received_to: str | None = None,
    meter: ReadMeter | None = None,
) -> list[sqlite3.Row]:
    where = []
    params: list[Any] = []
    if unattributed:
        where.append("rl.park_id IS NULL")
        where.append("rl.status = 'pending'")
        where.append("NOT EXISTS (SELECT 1 FROM clarification c WHERE c.receipt_id = rl.id)")
    else:
        where.append("rl.park_id = ?")
        params.append(park_id)
    if batch_ids is not None:
        if not batch_ids:
            return []
        placeholders = ",".join("?" for _ in batch_ids)
        where.append(f"rl.batch_id IN ({placeholders})")
        params.extend(batch_ids)
    if received_from is not None:
        where.append("rl.received_at >= ?")
        params.append(received_from)
    if received_to is not None:
        where.append("rl.received_at <= ?")
        params.append(received_to)

    sql = (
        "SELECT rl.id AS receipt_id, rl.quantity, rl.received_at, rl.status, "
        "rl.warehouse_id, rl.candidate_warehouse_id, "
        "(SELECT code FROM delivery_batch db WHERE db.id = rl.batch_id) AS batch_code "
        "FROM receipt_line rl "
        f"WHERE {' AND '.join(where)} "
        "ORDER BY rl.received_at, rl.id"
    )
    if meter is not None:
        meter.source_sql.append(sql)
    rows = conn.execute(sql, params).fetchall()
    if meter is not None:
        meter.source_receipt_ids.extend(int(row["receipt_id"]) for row in rows)
    return rows


def _tags_for_receipts(
    conn: sqlite3.Connection, receipt_ids: Sequence[int], meter: ReadMeter | None = None
) -> dict[int, list[dict[str, str]]]:
    if not receipt_ids:
        return {}
    placeholders = ",".join("?" for _ in receipt_ids)
    sql = (
        "SELECT receipt_id, code, source FROM receipt_tag "
        f"WHERE receipt_id IN ({placeholders}) ORDER BY receipt_id, code"
    )
    if meter is not None:
        meter.tag_sql.append(sql)
    rows = conn.execute(sql, list(receipt_ids)).fetchall()
    if meter is not None:
        meter.tag_rows += len(rows)
    result: dict[int, list[dict[str, str]]] = defaultdict(list)
    for row in rows:
        result[int(row["receipt_id"])].append({"code": row["code"], "source": row["source"]})
    return result


def _build_lines(
    conn: sqlite3.Connection,
    source_rows: Sequence[sqlite3.Row],
    active: Mapping[int, bool],
    meter: ReadMeter | None = None,
) -> tuple[list[dict[str, Any]], int]:
    tags = _tags_for_receipts(conn, [int(row["receipt_id"]) for row in source_rows], meter)
    lines: list[dict[str, Any]] = []
    total = 0
    warehouse_codes: dict[int, str] = {}
    for row in source_rows:
        source_warehouse_id = row["warehouse_id"]
        assigned = (
            row["status"] == "assigned"
            and source_warehouse_id is not None
            and bool(active.get(int(source_warehouse_id), False))
        )
        source_warehouse_code = None
        if source_warehouse_id is not None:
            code = warehouse_codes.get(int(source_warehouse_id))
            if code is None:
                warehouse = conn.execute(
                    "SELECT code FROM sub_warehouse WHERE id = ?", (source_warehouse_id,)
                ).fetchone()
                code = warehouse["code"] if warehouse else ""
                warehouse_codes[int(source_warehouse_id)] = code
            source_warehouse_code = code or None
        tag_rows = tags.get(int(row["receipt_id"]), [])
        quantity = int(row["quantity"])
        total += quantity
        lines.append(
            {
                "receipt_id": int(row["receipt_id"]),
                "warehouse_id": int(source_warehouse_id) if assigned else None,
                "warehouse_code": source_warehouse_code if assigned else None,
                "source_warehouse_code": source_warehouse_code,
                "attribution": ASSIGNED if assigned else PENDING,
                "batch_code": row["batch_code"],
                "quantity": quantity,
                "received_at": row["received_at"],
                "tag_codes": [tag["code"] for tag in tag_rows],
                "sort_key": f"{row['received_at']}|{int(row['receipt_id']):012d}",
            }
        )
    return lines, total


def _insert_report_version(
    conn: sqlite3.Connection,
    *,
    scope_key: str,
    kind: str,
    park_id: int | None,
    roster_id: int | None,
    total: int,
    query_scope: Mapping[str, Any],
    received_from: str | None,
    received_to: str | None,
    status: str,
    note: str | None,
    at: str,
) -> int:
    number = _next_version_number(conn, scope_key)
    published_at = at if status == PUBLISHED else None
    return int(
        conn.execute(
            "INSERT INTO report_version "
            "(scope_key, kind, park_id, number, status, roster_id, total_quantity, "
            " query_scope, received_from, received_to, created_at, published_at, note) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                scope_key,
                kind,
                park_id,
                number,
                status,
                roster_id,
                total,
                _json(dict(query_scope)),
                received_from,
                received_to,
                at,
                published_at,
                note,
            ),
        ).lastrowid
    )


def _insert_report_lines(
    conn: sqlite3.Connection, version_id: int, lines: Sequence[Mapping[str, Any]]
) -> None:
    conn.executemany(
        "INSERT INTO report_line "
        "(version_id, receipt_id, warehouse_id, warehouse_code, source_warehouse_code, "
        " attribution, batch_code, quantity, received_at, tag_codes, sort_key) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                version_id,
                line["receipt_id"],
                line["warehouse_id"],
                line["warehouse_code"],
                line["source_warehouse_code"],
                line["attribution"],
                line["batch_code"],
                line["quantity"],
                line["received_at"],
                _json(line["tag_codes"]),
                line["sort_key"],
            )
            for line in lines
        ],
    )


def publish_park_report(
    conn: sqlite3.Connection,
    park_code: str,
    *,
    batch_codes: Sequence[str] | None = None,
    received_from: str | None = None,
    received_to: str | None = None,
    roster_id: int | None = None,
    note: str | None = None,
    at: str | None = None,
    fault_after_subtotal: bool = False,
    fault_before_publish: bool = False,
    meter: ReadMeter | None = None,
) -> dict[str, Any]:
    """Publish a new immutable report version for a park.

    ``fault_after_subtotal`` commits only the subtotal draft, simulating an
    abort after the subtotal write but before member confirmation. Readers
    never see drafts; ``recover_incomplete`` removes them.

    ``fault_before_publish`` stages the draft and its lines but leaves the
    status as draft, again invisible to readers.
    """

    park = _park(conn, park_code)
    if roster_id is None:
        roster = _latest_roster(conn, park["id"])
        if roster is None:
            raise NotFound(f"park {park_code!r} has no roster")
        roster_id = int(roster["id"])
    else:
        roster = conn.execute("SELECT * FROM roster_version WHERE id = ?", (roster_id,)).fetchone()
        if roster is None or int(roster["park_id"]) != int(park["id"]):
            raise NotFound(f"roster {roster_id} does not belong to park {park_code!r}")

    at = at or utcnow()
    active = _active_warehouses(conn, roster_id)
    batch_ids = (
        _batch_ids_for_codes(conn, batch_codes, park_id=int(park["id"])) if batch_codes else None
    )
    source_rows = _fetch_source_lines(
        conn,
        park_id=int(park["id"]),
        batch_ids=batch_ids,
        received_from=received_from,
        received_to=received_to,
        meter=meter,
    )
    lines, total = _build_lines(conn, source_rows, active, meter)
    scope_key = park_code
    selected_batches = sorted({line["batch_code"] for line in lines})
    query_scope = {
        "scope_key": scope_key,
        "kind": "park",
        "park_code": park_code,
        "batch_codes": selected_batches,
        "roster_id": roster_id,
        "roster_number": int(roster["number"]),
        "received_from": received_from,
        "received_to": received_to,
    }

    if fault_after_subtotal:
        with transaction(conn):
            version_id = _insert_report_version(
                conn,
                scope_key=scope_key,
                kind="park",
                park_id=int(park["id"]),
                roster_id=roster_id,
                total=total,
                query_scope=query_scope,
                received_from=received_from,
                received_to=received_to,
                status=DRAFT,
                note=note or "aborted after subtotal",
                at=at,
            )
        raise ReportAborted(
            f"report {scope_key} draft {version_id} stopped after subtotal; "
            "member lines were not confirmed"
        )

    if fault_before_publish:
        with transaction(conn):
            version_id = _insert_report_version(
                conn,
                scope_key=scope_key,
                kind="park",
                park_id=int(park["id"]),
                roster_id=roster_id,
                total=total,
                query_scope=query_scope,
                received_from=received_from,
                received_to=received_to,
                status=DRAFT,
                note=note or "aborted before publication",
                at=at,
            )
            _insert_report_lines(conn, version_id, lines)
        raise ReportAborted(
            f"report {scope_key} draft {version_id} staged lines but was not published"
        )

    with transaction(conn):
        version_id = _insert_report_version(
            conn,
            scope_key=scope_key,
            kind="park",
            park_id=int(park["id"]),
            roster_id=roster_id,
            total=total,
            query_scope=query_scope,
            received_from=received_from,
            received_to=received_to,
            status=DRAFT,
            note=note,
            at=at,
        )
        _insert_report_lines(conn, version_id, lines)
        conn.execute(
            "UPDATE report_version SET status = ?, published_at = ? WHERE id = ?",
            (PUBLISHED, at, version_id),
        )
        _set_scope_pointer(conn, scope_key, version_id, note)

    return get_version(conn, version_id)


def publish_unattributed_report(
    conn: sqlite3.Connection,
    *,
    batch_codes: Sequence[str] | None = None,
    received_from: str | None = None,
    received_to: str | None = None,
    note: str | None = None,
    at: str | None = None,
    meter: ReadMeter | None = None,
) -> dict[str, Any]:
    """Publish the separately recorded receipt whose park is still unknown."""

    at = at or utcnow()
    batch_ids = _batch_ids_for_codes(conn, batch_codes, unattributed=True) if batch_codes else None
    source_rows = _fetch_source_lines(
        conn,
        unattributed=True,
        batch_ids=batch_ids,
        received_from=received_from,
        received_to=received_to,
        meter=meter,
    )
    lines, total = _build_lines(conn, source_rows, {}, meter)
    selected_batches = sorted({line["batch_code"] for line in lines})
    query_scope = {
        "scope_key": UNATTRIBUTED,
        "kind": "unattributed",
        "park_code": None,
        "batch_codes": selected_batches,
        "received_from": received_from,
        "received_to": received_to,
    }
    with transaction(conn):
        version_id = _insert_report_version(
            conn,
            scope_key=UNATTRIBUTED,
            kind="unattributed",
            park_id=None,
            roster_id=None,
            total=total,
            query_scope=query_scope,
            received_from=received_from,
            received_to=received_to,
            status=DRAFT,
            note=note,
            at=at,
        )
        _insert_report_lines(conn, version_id, lines)
        conn.execute(
            "UPDATE report_version SET status = ?, published_at = ? WHERE id = ?",
            (PUBLISHED, at, version_id),
        )
        _set_scope_pointer(conn, UNATTRIBUTED, version_id, note)
    return get_version(conn, version_id)


def recover_incomplete(conn: sqlite3.Connection) -> dict[str, Any]:
    """Remove unpublished drafts left by an abort.

    Published snapshots and scope pointers are untouched, so a reader reopening
    the database still sees the last consistent published version.
    """

    with transaction(conn):
        drafts = conn.execute(
            "SELECT id, scope_key, number, total_quantity FROM report_version WHERE status = ?",
            (DRAFT,),
        ).fetchall()
        ids = [int(row["id"]) for row in drafts]
        if ids:
            placeholders = ",".join("?" for _ in ids)
            conn.execute(f"DELETE FROM report_line WHERE version_id IN ({placeholders})", ids)
            conn.execute(f"DELETE FROM report_version WHERE id IN ({placeholders})", ids)
    return {
        "removed": len(ids),
        "drafts": [dict(row) for row in drafts],
    }


# ---------------------------------------------------------------------------
# Clarification (exactly once)
# ---------------------------------------------------------------------------


def clarify_receipt(
    conn: sqlite3.Connection,
    receipt_id: int,
    park_code: str,
    warehouse_code: str,
    *,
    applied_by: str,
    note: str | None = None,
    at: str | None = None,
    meter: ReadMeter | None = None,
) -> dict[str, Any]:
    """Attach a pending receipt to a warehouse and republish only that park.

    The unique clarification row is inserted before the source update and the
    report publication, inside one transaction. A second call raises
    :class:`AlreadyClarified` without creating another version.
    """

    at = at or utcnow()
    park = _park(conn, park_code)
    warehouse = _warehouse(conn, int(park["id"]), warehouse_code)

    with transaction(conn):
        receipt = conn.execute("SELECT * FROM receipt_line WHERE id = ?", (receipt_id,)).fetchone()
        if receipt is None:
            raise NotFound(f"receipt {receipt_id} not found")
        if receipt["status"] != PENDING:
            existing = conn.execute(
                "SELECT * FROM clarification WHERE receipt_id = ?", (receipt_id,)
            ).fetchone()
            if existing is not None:
                raise AlreadyClarified(
                    f"receipt {receipt_id} was already clarified into "
                    f"{existing['park_id']}/{existing['warehouse_id']}"
                )
            raise AlreadyClarified(f"receipt {receipt_id} is not pending")

        existing = conn.execute(
            "SELECT * FROM clarification WHERE receipt_id = ?", (receipt_id,)
        ).fetchone()
        if existing is not None:
            raise AlreadyClarified(f"receipt {receipt_id} was already clarified")

        try:
            clarification_id = conn.execute(
                "INSERT INTO clarification "
                "(receipt_id, park_id, warehouse_id, applied_version_id, applied_at, applied_by, note) "
                "VALUES (?, ?, ?, NULL, ?, ?, ?)",
                (receipt_id, park["id"], warehouse["id"], at, applied_by, note),
            ).lastrowid
        except sqlite3.IntegrityError as exc:
            raise AlreadyClarified(f"receipt {receipt_id} was already clarified") from exc

        conn.execute(
            "UPDATE receipt_line SET park_id = ?, candidate_park_id = NULL, "
            "warehouse_id = ?, candidate_warehouse_id = NULL, status = 'assigned', "
            "note = COALESCE(?, note) WHERE id = ?",
            (park["id"], warehouse["id"], note, receipt_id),
        )

        old_scope = _current_version_row(conn, park_code)
        old_scope_json = _load_json(old_scope["query_scope"], {}) if old_scope else {}
        batch_codes = list(old_scope_json.get("batch_codes") or [])
        batch = conn.execute(
            "SELECT code FROM delivery_batch WHERE id = ?", (receipt["batch_id"],)
        ).fetchone()
        if batch is not None and batch["code"] not in batch_codes:
            batch_codes.append(batch["code"])
        if not batch_codes:
            batch_codes = [
                row["code"]
                for row in conn.execute(
                    "SELECT code FROM delivery_batch WHERE park_id = ? ORDER BY code",
                    (park["id"],),
                ).fetchall()
            ]

        version = _publish_park_report_locked(
            conn,
            park_code=park_code,
            batch_codes=batch_codes,
            received_from=old_scope_json.get("received_from"),
            received_to=old_scope_json.get("received_to"),
            roster_id=None,
            note=(
                note
                or f"clarification {clarification_id}: receipt {receipt_id} "
                f"-> {park_code}/{warehouse_code}"
            ),
            at=at,
            meter=meter,
        )

        conn.execute(
            "UPDATE clarification SET applied_version_id = ? WHERE id = ?",
            (version["version_id"], clarification_id),
        )
        _set_scope_pointer(
            conn,
            UNATTRIBUTED,
            None,
            f"resolved by clarification {clarification_id} into {park_code}/{warehouse_code}",
        )

    return {
        "clarification_id": clarification_id,
        "receipt_id": receipt_id,
        "park_code": park_code,
        "warehouse_code": warehouse_code,
        "applied_version": version,
    }


def _publish_park_report_locked(
    conn: sqlite3.Connection,
    *,
    park_code: str,
    batch_codes: Sequence[str] | None,
    received_from: str | None,
    received_to: str | None,
    roster_id: int | None,
    note: str | None,
    at: str,
    meter: ReadMeter | None = None,
) -> dict[str, Any]:
    """Publish inside an existing transaction (no nested commit)."""

    park = _park(conn, park_code)
    if roster_id is None:
        roster = _latest_roster(conn, int(park["id"]))
    else:
        roster = conn.execute("SELECT * FROM roster_version WHERE id = ?", (roster_id,)).fetchone()
    if roster is None:
        raise NotFound(f"park {park_code!r} has no roster")
    roster_id = int(roster["id"])
    active = _active_warehouses(conn, roster_id)
    batch_ids = (
        _batch_ids_for_codes(conn, batch_codes, park_id=int(park["id"])) if batch_codes else None
    )
    source_rows = _fetch_source_lines(
        conn,
        park_id=int(park["id"]),
        batch_ids=batch_ids,
        received_from=received_from,
        received_to=received_to,
        meter=meter,
    )
    lines, total = _build_lines(conn, source_rows, active, meter)
    selected_batches = sorted({line["batch_code"] for line in lines})
    query_scope = {
        "scope_key": park_code,
        "kind": "park",
        "park_code": park_code,
        "batch_codes": selected_batches,
        "roster_id": roster_id,
        "roster_number": int(roster["number"]),
        "received_from": received_from,
        "received_to": received_to,
    }
    version_id = _insert_report_version(
        conn,
        scope_key=park_code,
        kind="park",
        park_id=int(park["id"]),
        roster_id=roster_id,
        total=total,
        query_scope=query_scope,
        received_from=received_from,
        received_to=received_to,
        status=DRAFT,
        note=note,
        at=at,
    )
    _insert_report_lines(conn, version_id, lines)
    conn.execute(
        "UPDATE report_version SET status = ?, published_at = ? WHERE id = ?",
        (PUBLISHED, at, version_id),
    )
    _set_scope_pointer(conn, park_code, version_id, note)
    return get_version(conn, version_id)


# ---------------------------------------------------------------------------
# Querying published versions
# ---------------------------------------------------------------------------


def _current_version_row(conn: sqlite3.Connection, scope_key: str) -> sqlite3.Row | None:
    pointer = conn.execute(
        "SELECT * FROM scope_pointer WHERE scope_key = ?", (scope_key,)
    ).fetchone()
    if pointer is None or pointer["current_version_id"] is None:
        return None
    return conn.execute(
        "SELECT * FROM report_version WHERE id = ? AND status = ?",
        (pointer["current_version_id"], PUBLISHED),
    ).fetchone()


def get_version(
    conn: sqlite3.Connection, version_id: int, *, published_only: bool = True
) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM report_version WHERE id = ?", (version_id,)).fetchone()
    if row is None:
        raise NotFound(f"report version {version_id} not found")
    if published_only and row["status"] != PUBLISHED:
        raise NotFound(f"report version {version_id} is not published")
    park_code = None
    if row["park_id"] is not None:
        park = conn.execute("SELECT code FROM park WHERE id = ?", (row["park_id"],)).fetchone()
        park_code = park["code"] if park else None
    roster = _roster_members(conn, int(row["roster_id"])) if row["roster_id"] is not None else []
    batch_totals = {
        item["batch_code"]: int(item["total"])
        for item in conn.execute(
            "SELECT batch_code, SUM(quantity) AS total FROM report_line "
            "WHERE version_id = ? GROUP BY batch_code ORDER BY batch_code",
            (version_id,),
        ).fetchall()
    }
    warehouse_totals = {member["warehouse_code"]: 0 for member in roster if member["active"]}
    pending_quantity = 0
    pending_sources: dict[str, int] = {}
    for item in conn.execute(
        "SELECT warehouse_code, source_warehouse_code, attribution, quantity "
        "FROM report_line WHERE version_id = ?",
        (version_id,),
    ).fetchall():
        if item["attribution"] == ASSIGNED and item["warehouse_code"] is not None:
            warehouse_totals[item["warehouse_code"]] = warehouse_totals.get(
                item["warehouse_code"], 0
            ) + int(item["quantity"])
        else:
            pending_quantity += int(item["quantity"])
            source = item["source_warehouse_code"] or "unknown"
            pending_sources[source] = pending_sources.get(source, 0) + int(item["quantity"])
    return {
        "version_id": int(row["id"]),
        "scope_key": row["scope_key"],
        "kind": row["kind"],
        "park_code": park_code,
        "number": int(row["number"]),
        "status": row["status"],
        "total_quantity": int(row["total_quantity"]),
        "batch_totals": batch_totals,
        "warehouse_totals": warehouse_totals,
        "pending_quantity": pending_quantity,
        "pending_sources": pending_sources,
        "roster": roster,
        "query_scope": _load_json(row["query_scope"], {}),
        "received_from": row["received_from"],
        "received_to": row["received_to"],
        "created_at": row["created_at"],
        "published_at": row["published_at"],
        "note": row["note"],
    }


def _encode_cursor(version_id: int, sort_key: str) -> str:
    return f"v{version_id}:{sort_key}"


def _decode_cursor(cursor: str | None) -> tuple[int | None, str | None]:
    if cursor is None:
        return None, None
    if cursor.startswith("v") and ":" in cursor:
        version_part, sort_key = cursor[1:].split(":", 1)
        if version_part.isdigit():
            return int(version_part), sort_key
    return None, cursor


def _report_page(
    conn: sqlite3.Connection,
    version: Mapping[str, Any],
    *,
    limit: int,
    after: str | None,
    meter: ReadMeter | None,
    include_tags: bool,
) -> dict[str, Any]:
    if limit <= 0:
        raise ValueError("limit must be positive")
    cursor_version, after_key = _decode_cursor(after)
    if cursor_version is not None and cursor_version != version["version_id"]:
        raise ReportingError(
            f"cursor belongs to report version {cursor_version}, not {version['version_id']}"
        )
    if after_key is None:
        rows = conn.execute(
            "SELECT * FROM report_line WHERE version_id = ? ORDER BY sort_key, id LIMIT ?",
            (version["version_id"], limit + 1),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM report_line WHERE version_id = ? AND sort_key > ? "
            "ORDER BY sort_key, id LIMIT ?",
            (version["version_id"], after_key, limit + 1),
        ).fetchall()

    if meter is not None:
        meter.report_sql.append(
            "SELECT ... FROM report_line WHERE version_id = ?"
            + (" AND sort_key > ?" if after_key is not None else "")
            + " ORDER BY sort_key, id LIMIT ?"
        )
        meter.version_rows += 1
        meter.report_receipt_ids.extend(int(row["receipt_id"]) for row in rows[:limit])

    has_more = len(rows) > limit
    page_rows = rows[:limit]
    tags: dict[int, list[dict[str, str]]] = {}
    if include_tags and page_rows:
        tags = _tags_for_receipts(conn, [int(row["receipt_id"]) for row in page_rows], meter)

    lines = []
    for row in page_rows:
        lines.append(
            {
                "receipt_id": int(row["receipt_id"]),
                "warehouse_code": row["warehouse_code"],
                "source_warehouse_code": row["source_warehouse_code"],
                "attribution": row["attribution"],
                "batch_code": row["batch_code"],
                "quantity": int(row["quantity"]),
                "received_at": row["received_at"],
                "tag_codes": _load_json(row["tag_codes"], []),
                "tags": tags.get(int(row["receipt_id"]), []),
                "sort_key": row["sort_key"],
            }
        )
    next_cursor = (
        _encode_cursor(version["version_id"], lines[-1]["sort_key"]) if has_more and lines else None
    )
    return {
        **version,
        "lines": lines,
        "page_size": limit,
        "after": after,
        "next_cursor": next_cursor,
        "has_more": has_more,
    }


def query_version(
    conn: sqlite3.Connection,
    version_id: int,
    *,
    limit: int = 50,
    after: str | None = None,
    meter: ReadMeter | None = None,
    include_tags: bool = True,
) -> dict[str, Any]:
    version = get_version(conn, version_id, published_only=True)
    return _report_page(
        conn, version, limit=limit, after=after, meter=meter, include_tags=include_tags
    )


def current_report(
    conn: sqlite3.Connection,
    scope_key: str,
    *,
    limit: int = 50,
    after: str | None = None,
    meter: ReadMeter | None = None,
    include_tags: bool = True,
) -> dict[str, Any]:
    row = _current_version_row(conn, scope_key)
    if row is None:
        pointer = conn.execute(
            "SELECT * FROM scope_pointer WHERE scope_key = ?", (scope_key,)
        ).fetchone()
        return {
            "version_id": None,
            "scope_key": scope_key,
            "kind": "unattributed" if scope_key == UNATTRIBUTED else "park",
            "park_code": None if scope_key == UNATTRIBUTED else scope_key,
            "number": None,
            "status": "resolved" if pointer is not None else "empty",
            "total_quantity": 0,
            "batch_totals": {},
            "warehouse_totals": {},
            "pending_quantity": 0,
            "pending_sources": {},
            "roster": [],
            "query_scope": {},
            "received_from": None,
            "received_to": None,
            "created_at": None,
            "published_at": None,
            "note": pointer["note"] if pointer is not None else None,
            "lines": [],
            "page_size": limit,
            "after": after,
            "next_cursor": None,
            "has_more": False,
        }
    return query_version(
        conn,
        int(row["id"]),
        limit=limit,
        after=after,
        meter=meter,
        include_tags=include_tags,
    )


def list_versions(
    conn: sqlite3.Connection, *, scope_key: str | None = None, include_drafts: bool = False
) -> list[dict[str, Any]]:
    where = []
    params: list[Any] = []
    if scope_key is not None:
        where.append("rv.scope_key = ?")
        params.append(scope_key)
    if not include_drafts:
        where.append("rv.status = 'published'")
    sql = (
        "SELECT rv.*, p.code AS park_code FROM report_version rv "
        "LEFT JOIN park p ON p.id = rv.park_id "
        + (f"WHERE {' AND '.join(where)} " if where else "")
        + "ORDER BY rv.scope_key, rv.number"
    )
    rows = conn.execute(sql, params).fetchall()
    return [
        {
            "version_id": int(row["id"]),
            "scope_key": row["scope_key"],
            "kind": row["kind"],
            "park_code": row["park_code"],
            "number": int(row["number"]),
            "status": row["status"],
            "total_quantity": int(row["total_quantity"]),
            "published_at": row["published_at"],
            "query_scope": _load_json(row["query_scope"], {}),
            "note": row["note"],
            "current": _is_current(conn, row["scope_key"], int(row["id"])),
        }
        for row in rows
    ]


def _is_current(conn: sqlite3.Connection, scope_key: str, version_id: int) -> bool:
    pointer = conn.execute(
        "SELECT current_version_id FROM scope_pointer WHERE scope_key = ?", (scope_key,)
    ).fetchone()
    return pointer is not None and pointer["current_version_id"] == version_id


def list_clarifications(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT c.*, p.code AS park_code, w.code AS warehouse_code, rv.number AS version_number "
        "FROM clarification c "
        "JOIN park p ON p.id = c.park_id "
        "JOIN sub_warehouse w ON w.id = c.warehouse_id "
        "LEFT JOIN report_version rv ON rv.id = c.applied_version_id "
        "ORDER BY c.id"
    ).fetchall()
    return [
        {
            "clarification_id": int(row["id"]),
            "receipt_id": int(row["receipt_id"]),
            "park_code": row["park_code"],
            "warehouse_code": row["warehouse_code"],
            "applied_version_id": row["applied_version_id"],
            "applied_version_number": row["version_number"],
            "applied_at": row["applied_at"],
            "applied_by": row["applied_by"],
            "note": row["note"],
        }
        for row in rows
    ]


# ---------------------------------------------------------------------------
# Emissions / audit
# ---------------------------------------------------------------------------


def record_emission(
    conn: sqlite3.Connection,
    version_id: int,
    *,
    issued_by: str,
    purpose: str = "daily-report",
    query_scope: Mapping[str, Any] | None = None,
    received_from: str | None = None,
    received_to: str | None = None,
    at: str | None = None,
) -> dict[str, Any]:
    version = get_version(conn, version_id, published_only=True)
    emission_id = conn.execute(
        "INSERT INTO report_emission "
        "(version_id, park_id, issued_at, issued_by, purpose, query_scope, "
        " received_from, received_to) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            version_id,
            None if version["park_code"] is None else _park(conn, version["park_code"])["id"],
            at or utcnow(),
            issued_by,
            purpose,
            _json(dict(query_scope or version["query_scope"])),
            received_from if received_from is not None else version["received_from"],
            received_to if received_to is not None else version["received_to"],
        ),
    ).lastrowid
    return audit_emission(conn, int(emission_id))


def audit_emission(conn: sqlite3.Connection, emission_id: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT e.*, rv.scope_key, rv.number, rv.total_quantity, rv.kind, "
        "p.code AS park_code "
        "FROM report_emission e "
        "JOIN report_version rv ON rv.id = e.version_id "
        "LEFT JOIN park p ON p.id = e.park_id "
        "WHERE e.id = ?",
        (emission_id,),
    ).fetchone()
    if row is None:
        raise NotFound(f"emission {emission_id} not found")
    return _emission_row(row)


def list_emissions(
    conn: sqlite3.Connection, *, scope_key: str | None = None
) -> list[dict[str, Any]]:
    where = []
    params: list[Any] = []
    if scope_key is not None:
        where.append("rv.scope_key = ?")
        params.append(scope_key)
    sql = (
        "SELECT e.*, rv.scope_key, rv.number, rv.total_quantity, rv.kind, "
        "p.code AS park_code "
        "FROM report_emission e "
        "JOIN report_version rv ON rv.id = e.version_id "
        "LEFT JOIN park p ON p.id = e.park_id "
        + (f"WHERE {' AND '.join(where)} " if where else "")
        + "ORDER BY e.issued_at, e.id"
    )
    return [_emission_row(row) for row in conn.execute(sql, params).fetchall()]


def _emission_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "emission_id": int(row["id"]),
        "version_id": int(row["version_id"]),
        "scope_key": row["scope_key"],
        "kind": row["kind"],
        "park_code": row["park_code"],
        "version_number": int(row["number"]),
        "total_quantity": int(row["total_quantity"]),
        "issued_at": row["issued_at"],
        "issued_by": row["issued_by"],
        "purpose": row["purpose"],
        "query_scope": _load_json(row["query_scope"], {}),
        "received_from": row["received_from"],
        "received_to": row["received_to"],
    }


# ---------------------------------------------------------------------------
# Read inspection
# ---------------------------------------------------------------------------


def scoped_read_plan(
    conn: sqlite3.Connection,
    *,
    park_code: str,
    batch_codes: Sequence[str] | None = None,
    received_from: str | None = None,
    received_to: str | None = None,
) -> list[str]:
    """Return the SQLite query plan for the source read used by a report build."""

    park = _park(conn, park_code)
    where = ["rl.park_id = ?"]
    params: list[Any] = [park["id"]]
    if batch_codes:
        batch_ids = _batch_ids_for_codes(conn, batch_codes, park_id=int(park["id"]))
        placeholders = ",".join("?" for _ in batch_ids)
        where.append(f"rl.batch_id IN ({placeholders})")
        params.extend(batch_ids)
    if received_from is not None:
        where.append("rl.received_at >= ?")
        params.append(received_from)
    if received_to is not None:
        where.append("rl.received_at <= ?")
        params.append(received_to)
    sql = (
        "EXPLAIN QUERY PLAN SELECT rl.id, rl.quantity FROM receipt_line rl "
        f"WHERE {' AND '.join(where)} ORDER BY rl.received_at, rl.id"
    )
    rows = conn.execute(sql, params).fetchall()
    return [row["detail"] for row in rows]


def count_scoped_source_rows(
    conn: sqlite3.Connection,
    *,
    park_code: str,
    batch_codes: Sequence[str] | None = None,
    received_from: str | None = None,
    received_to: str | None = None,
) -> int:
    """Count the source rows a scoped report read would materialize."""

    park = _park(conn, park_code)
    where = ["rl.park_id = ?"]
    params: list[Any] = [park["id"]]
    if batch_codes:
        batch_ids = _batch_ids_for_codes(conn, batch_codes, park_id=int(park["id"]))
        placeholders = ",".join("?" for _ in batch_ids)
        where.append(f"rl.batch_id IN ({placeholders})")
        params.extend(batch_ids)
    if received_from is not None:
        where.append("rl.received_at >= ?")
        params.append(received_from)
    if received_to is not None:
        where.append("rl.received_at <= ?")
        params.append(received_to)
    row = conn.execute(
        f"SELECT COUNT(*) AS n FROM receipt_line rl WHERE {' AND '.join(where)}", params
    ).fetchone()
    return int(row["n"])


def scoped_read_is_indexed(
    conn: sqlite3.Connection,
    *,
    park_code: str,
    batch_codes: Sequence[str] | None = None,
    received_from: str | None = None,
    received_to: str | None = None,
) -> bool:
    plan = scoped_read_plan(
        conn,
        park_code=park_code,
        batch_codes=batch_codes,
        received_from=received_from,
        received_to=received_to,
    )
    if not plan:
        return False
    if any("SCAN receipt_line" in item or "SCAN rl" in item for item in plan):
        return False
    return any("SEARCH" in item for item in plan)


def setup_demo_database(path: str | Path, *, unrelated: int = 200_000) -> sqlite3.Connection:
    """Create a database seeded with the scenario (optionally plus unrelated rows)."""

    path = Path(path)
    if path.exists():
        path.unlink()
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(path) + suffix)
        if sidecar.exists():
            sidecar.unlink()
    conn = connect(path)
    seed_domain(conn)
    if unrelated:
        seed_unrelated(conn, unrelated)
    return conn


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


def _check(checks: list[dict[str, Any]], name: str, passed: bool, detail: Any) -> None:
    checks.append({"name": name, "passed": bool(passed), "detail": detail})


def verify_all(conn: sqlite3.Connection) -> dict[str, Any]:
    """Verify the scenario invariants against the database itself."""

    checks: list[dict[str, Any]] = []
    p_versions = list_versions(conn, scope_key="P")
    q_versions = list_versions(conn, scope_key="Q")
    u_versions = list_versions(conn, scope_key=UNATTRIBUTED)

    if len(p_versions) < 2 or len(q_versions) < 2:
        return {"passed": False, "checks": [], "error": "expected demo history is missing"}
    if len(q_versions) != 2:
        return {
            "passed": False,
            "checks": [],
            "error": f"Q should have exactly two published versions, found {len(q_versions)}",
        }

    original_p = query_version(conn, p_versions[0]["version_id"], limit=500)
    current_p = current_report(conn, "P", limit=500)
    original_q = query_version(conn, q_versions[0]["version_id"], limit=500)
    clarified_q = current_report(conn, "Q", limit=500)

    _check(
        checks,
        "original P: A=4, B=8, total=12",
        original_p["warehouse_totals"] == {"A": 4, "B": 8} and original_p["total_quantity"] == 12,
        {
            "warehouse_totals": original_p["warehouse_totals"],
            "total_quantity": original_p["total_quantity"],
        },
    )
    a_lines = [line for line in original_p["lines"] if line["warehouse_code"] == "A"]
    _check(
        checks,
        "A is counted once despite two matching tags",
        len(a_lines) == 1 and a_lines[0]["quantity"] == 4 and len(a_lines[0]["tag_codes"]) == 2,
        {
            "line_count": len(a_lines),
            "quantity": a_lines[0]["quantity"] if a_lines else None,
            "tag_codes": a_lines[0]["tag_codes"] if a_lines else [],
        },
    )
    _check(
        checks,
        "original Q: C=7",
        original_q["warehouse_totals"] == {"C": 7},
        original_q["warehouse_totals"],
    )
    _check(
        checks,
        "unattributed receipt recorded as 5",
        len(u_versions) == 1 and u_versions[0]["total_quantity"] == 5,
        {
            "version_count": len(u_versions),
            "total_quantity": u_versions[0]["total_quantity"] if u_versions else None,
        },
    )
    _check(
        checks,
        "current P after B deactivation: A=4, pending=8, total=12",
        current_p["warehouse_totals"] == {"A": 4}
        and current_p["pending_quantity"] == 8
        and current_p["total_quantity"] == 12,
        {
            "warehouse_totals": current_p["warehouse_totals"],
            "pending_quantity": current_p["pending_quantity"],
            "total_quantity": current_p["total_quantity"],
        },
    )
    _check(
        checks,
        "old P version still shows B active and B=8",
        original_p["warehouse_totals"] == {"A": 4, "B": 8}
        and any(
            member["warehouse_code"] == "B" and member["active"] for member in original_p["roster"]
        ),
        {
            "warehouse_totals": original_p["warehouse_totals"],
            "roster": original_p["roster"],
        },
    )
    _check(
        checks,
        "current Q after clarification: C=12",
        clarified_q["warehouse_totals"] == {"C": 12} and clarified_q["total_quantity"] == 12,
        {
            "warehouse_totals": clarified_q["warehouse_totals"],
            "total_quantity": clarified_q["total_quantity"],
        },
    )
    _check(
        checks,
        "old Q version still shows C=7",
        original_q["warehouse_totals"] == {"C": 7},
        original_q["warehouse_totals"],
    )
    resolved = current_report(conn, UNATTRIBUTED)
    _check(
        checks,
        "old unattributed version remains queryable as 5",
        u_versions[0]["total_quantity"] == 5 and resolved["status"] == "resolved",
        {
            "old_total": u_versions[0]["total_quantity"],
            "current_status": resolved["status"],
        },
    )
    clarifications = list_clarifications(conn)
    _check(
        checks,
        "receipt clarified exactly once",
        len(clarifications) == 1
        and len(q_versions) == 2
        and clarifications[0]["applied_version_id"] == clarified_q["version_id"],
        {
            "clarification_count": len(clarifications),
            "q_version_count": len(q_versions),
            "clarification": clarifications,
        },
    )
    drafts = conn.execute(
        "SELECT COUNT(*) AS n FROM report_version WHERE status = 'draft'"
    ).fetchone()["n"]
    _check(checks, "no aborted draft is visible", drafts == 0, {"draft_rows": drafts})
    scoped_rows = count_scoped_source_rows(conn, park_code="P", batch_codes=["P-001"])
    total_rows = conn.execute("SELECT COUNT(*) AS n FROM receipt_line").fetchone()["n"]
    has_legacy = (
        conn.execute("SELECT 1 FROM delivery_batch WHERE code = 'P-LEGACY' LIMIT 1").fetchone()
        is not None
    )
    _check(
        checks,
        "scoped P rebuild reads only the P batch rows",
        scoped_rows == 2
        and scoped_read_is_indexed(conn, park_code="P", batch_codes=["P-001"])
        and (not has_legacy or total_rows >= 200_000),
        {
            "scoped_source_rows": scoped_rows,
            "total_receipt_rows": total_rows,
            "has_200k_unrelated": has_legacy,
            "indexed": scoped_read_is_indexed(conn, park_code="P", batch_codes=["P-001"]),
            "plan": scoped_read_plan(conn, park_code="P", batch_codes=["P-001"]),
        },
    )
    emissions = list_emissions(conn)
    _check(
        checks,
        "emissions distinguish the two P versions by version id and time",
        len(emissions) == 3
        and {item["version_number"] for item in emissions if item["scope_key"] == "P"} == {1, 2}
        and all(item["issued_at"] for item in emissions),
        emissions,
    )

    return {
        "passed": all(item["passed"] for item in checks),
        "checks": checks,
    }
