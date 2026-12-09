"""Canonical keyed store for duty-dashboard tickets.

The store is the single source of truth for the workbook builder.  It keeps
raw submissions (including re-submitted duplicates), canonical tickets with
immutable primary keys, explicit per-issuance scope membership, and
materialised-style aggregation queries that are indexed by
``(station_id, business_date)``.

A late correction is applied to one report only: it supersedes one ticket
version and inserts the next version.  The query trace recorded while doing
so is used by the acceptance checks to prove that the correction never
scans unrelated stations or the full history of tickets.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

from .model import (
    ROUND_MORNING,
    ROUND_SHIFT_END,
    SCOPE_ALL,
    SCOPE_END,
    SCOPE_MORNING,
    Issuance,
    Ticket,
)

SCHEMA = """
CREATE TABLE stations (
    station_id TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    region_id  TEXT NOT NULL,
    map_row    INTEGER NOT NULL,
    map_col    INTEGER NOT NULL
);
CREATE TABLE regions (
    region_id   TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    panel_row1  INTEGER NOT NULL,
    panel_col1  INTEGER NOT NULL,
    panel_row2  INTEGER NOT NULL,
    panel_col2  INTEGER NOT NULL,
    color       TEXT NOT NULL,
    title_color TEXT NOT NULL
);
CREATE TABLE issuances (
    issuance_id TEXT PRIMARY KEY,
    label       TEXT NOT NULL,
    issued_at   TEXT NOT NULL,
    note        TEXT NOT NULL
);
CREATE TABLE batches (
    batch_id    TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    received_at TEXT NOT NULL,
    replaced_by TEXT
);
CREATE TABLE ingest_rows (
    ingest_id          TEXT PRIMARY KEY,
    batch_id           TEXT NOT NULL,
    source_ticket_no   TEXT NOT NULL,
    dedupe_key         TEXT NOT NULL,
    station_id         TEXT NOT NULL,
    business_date      TEXT NOT NULL,
    quantity           REAL NOT NULL,
    payload_sha        TEXT NOT NULL,
    received_at        TEXT NOT NULL,
    duplicate_of_ingest TEXT
);
CREATE TABLE tickets (
    ticket_id      TEXT PRIMARY KEY,
    report_id      TEXT NOT NULL,
    version        INTEGER NOT NULL,
    correction_of  TEXT,
    status         TEXT NOT NULL,
    station_id     TEXT NOT NULL,
    batch_id       TEXT NOT NULL,
    source_id      TEXT NOT NULL,
    source_name    TEXT NOT NULL,
    round          TEXT NOT NULL,
    business_date  TEXT NOT NULL,
    quantity       REAL NOT NULL,
    dedupe_key     TEXT NOT NULL UNIQUE,
    received_at    TEXT NOT NULL,
    introduced_in  TEXT NOT NULL
);
CREATE INDEX idx_tickets_report ON tickets(report_id);
CREATE INDEX idx_tickets_station_date ON tickets(station_id, business_date);
CREATE INDEX idx_tickets_dedupe ON tickets(dedupe_key);
CREATE TABLE scope_members (
    issuance_id TEXT NOT NULL,
    ticket_id   TEXT NOT NULL,
    PRIMARY KEY (issuance_id, ticket_id)
) WITHOUT ROWID;
CREATE TABLE batch_tickets (
    batch_id  TEXT NOT NULL,
    ticket_id TEXT NOT NULL,
    role      TEXT NOT NULL,
    PRIMARY KEY (batch_id, ticket_id)
) WITHOUT ROWID;
CREATE TABLE correction_events (
    event_id      TEXT PRIMARY KEY,
    report_id     TEXT NOT NULL,
    old_ticket_id TEXT NOT NULL,
    new_ticket_id TEXT NOT NULL,
    applied_at    TEXT NOT NULL,
    reason        TEXT NOT NULL
);
"""


@dataclass
class Aggregate:
    station_id: str
    business_date: str
    scope: str
    quantity: float
    ticket_ids: list[str] = field(default_factory=list)

    @property
    def ticket_count(self) -> int:
        return len(self.ticket_ids)


class DashboardStore:
    def __init__(self, path: str | Path | None = None, *, trace: bool = False,
                 reset: bool = True):
        self.path = str(path) if path is not None else ":memory:"
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            if reset and Path(self.path).exists():
                Path(self.path).unlink()
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        if reset:
            self.conn.executescript(SCHEMA)
        self.query_trace: list[str] = []
        if trace:
            self.conn.set_trace_callback(self._trace)

    def _trace(self, statement: str) -> None:
        self.query_trace.append(" ".join(statement.split()))

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def transaction(self):
        try:
            self.conn.execute("BEGIN")
            yield self.conn
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    # ---- reference data -------------------------------------------------

    def add_region(self, region) -> None:
        self.conn.execute(
            "INSERT INTO regions VALUES (?,?,?,?,?,?,?,?)",
            (region.region_id, region.name, region.panel_row1,
             region.panel_col1, region.panel_row2, region.panel_col2,
             region.color, region.title_color),
        )

    def add_station(self, station) -> None:
        self.conn.execute(
            "INSERT INTO stations(station_id,name,region_id,map_row,map_col) "
            "VALUES (?,?,?,?,?)",
            (station.station_id, station.name, station.region_id,
             station.map_row, station.map_col),
        )

    def add_issuance(self, issuance: Issuance) -> None:
        self.conn.execute(
            "INSERT INTO issuances VALUES (?,?,?,?)",
            (issuance.issuance_id, issuance.label, issuance.issued_at,
             issuance.note),
        )

    def add_batch(self, batch_id: str, title: str, received_at: str,
                  replaced_by: str | None = None) -> None:
        self.conn.execute(
            "INSERT INTO batches(batch_id,title,received_at,replaced_by) "
            "VALUES (?,?,?,?)",
            (batch_id, title, received_at, replaced_by),
        )

    def record_ingest(self, ingest_id: str, batch_id: str,
                      source_ticket_no: str, dedupe_key: str,
                      station_id: str, business_date: str, quantity: float,
                      payload_sha: str, received_at: str,
                      duplicate_of_ingest: str | None = None) -> None:
        """Record one raw submission row.

        Every physical intake is kept (including duplicate re-submissions).
        Canonical tickets are created separately through
        :meth:`register_ticket`, whose ``dedupe_key`` UNIQUE constraint is
        the hard guard against counting the same submission twice.
        """
        self.conn.execute(
            "INSERT INTO ingest_rows VALUES (?,?,?,?,?,?,?,?,?,?)",
            (ingest_id, batch_id, source_ticket_no, dedupe_key, station_id,
             business_date, quantity, payload_sha, received_at,
             duplicate_of_ingest),
        )

    def register_ticket(self, ticket: Ticket, *, batch_role: str = "primary") -> bool:
        """Insert a canonical ticket.

        Returns ``False`` when the ``dedupe_key`` already exists, i.e. the
        row is a same-copy re-submission and must not become a second
        ticket.
        """
        try:
            self.conn.execute(
                "INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (ticket.ticket_id, ticket.report_id, ticket.version,
                 ticket.correction_of, ticket.status, ticket.station_id,
                 ticket.batch_id, ticket.source_id, ticket.source_name,
                 ticket.round, ticket.business_date, ticket.quantity,
                 ticket.dedupe_key, ticket.received_at, ticket.introduced_in),
            )
        except sqlite3.IntegrityError:
            return False
        self.conn.execute(
            "INSERT OR IGNORE INTO batch_tickets(batch_id,ticket_id,role) "
            "VALUES (?,?,?)",
            (ticket.batch_id, ticket.ticket_id, batch_role),
        )
        return True

    def link_ticket_batch(self, batch_id: str, ticket_id: str,
                          role: str = "replacement") -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO batch_tickets(batch_id,ticket_id,role) "
            "VALUES (?,?,?)",
            (batch_id, ticket_id, role),
        )

    def add_scope(self, issuance_id: str, ticket_ids: Iterable[str]) -> None:
        self.conn.executemany(
            "INSERT OR REPLACE INTO scope_members(issuance_id,ticket_id) "
            "VALUES (?,?)",
            [(issuance_id, tid) for tid in ticket_ids],
        )

    def record_correction_event(self, event_id: str, report_id: str,
                                old_ticket_id: str, new_ticket_id: str,
                                applied_at: str, reason: str) -> None:
        self.conn.execute(
            "INSERT INTO correction_events VALUES (?,?,?,?,?,?)",
            (event_id, report_id, old_ticket_id, new_ticket_id,
             applied_at, reason),
        )
        self.conn.commit()

    def commit(self) -> None:
        self.conn.commit()

    # ---- reads ----------------------------------------------------------

    def stations(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM stations ORDER BY station_id"
        ).fetchall()

    def station(self, station_id: str) -> sqlite3.Row:
        row = self.conn.execute(
            "SELECT * FROM stations WHERE station_id=?", (station_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"unknown station_id {station_id!r}")
        return row

    def regions(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM regions ORDER BY region_id").fetchall()

    def issuance(self, issuance_id: str) -> sqlite3.Row:
        return self.conn.execute(
            "SELECT * FROM issuances WHERE issuance_id=?", (issuance_id,)
        ).fetchone()

    def batches_visible_at(self, issued_at: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM batches WHERE received_at <= ? "
            "ORDER BY received_at, batch_id",
            (issued_at,),
        ).fetchall()

    def ingest_rows_for_batches(self, batch_ids: Iterable[str]) -> list[sqlite3.Row]:
        ids = list(batch_ids)
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        return self.conn.execute(
            f"SELECT * FROM ingest_rows WHERE batch_id IN ({placeholders}) "
            "ORDER BY received_at, ingest_id",
            ids,
        ).fetchall()

    def ticket(self, ticket_id: str) -> sqlite3.Row:
        return self.conn.execute(
            "SELECT * FROM tickets WHERE ticket_id=?", (ticket_id,)
        ).fetchone()

    def tickets_in_scope(self, issuance_id: str) -> list[sqlite3.Row]:
        """The actual issued scope: explicit membership, ordered for display."""
        return self.conn.execute(
            "SELECT t.* FROM tickets t JOIN scope_members s "
            "ON s.ticket_id = t.ticket_id WHERE s.issuance_id=? "
            "ORDER BY t.business_date, t.station_id, t.round, t.ticket_id",
            (issuance_id,),
        ).fetchall()

    def history_predecessors(self, issuance_id: str) -> list[sqlite3.Row]:
        """Superseded ticket versions referenced by tickets in this scope."""
        return self.conn.execute(
            "SELECT DISTINCT t.* FROM tickets t "
            "WHERE t.status='superseded' AND t.ticket_id IN ("
            "  SELECT correction_of FROM tickets t2 JOIN scope_members s "
            "  ON s.ticket_id=t2.ticket_id WHERE s.issuance_id=? "
            "  AND t2.correction_of IS NOT NULL) "
            "ORDER BY t.business_date, t.ticket_id",
            (issuance_id,),
        ).fetchall()

    def all_ticket_ids(self) -> list[str]:
        return [r["ticket_id"] for r in self.conn.execute(
            "SELECT ticket_id FROM tickets ORDER BY ticket_id").fetchall()]

    def current_ticket_of_report(self, report_id: str) -> sqlite3.Row:
        """Current (highest version) ticket of a reported item."""
        return self.conn.execute(
            "SELECT * FROM tickets WHERE report_id=? "
            "ORDER BY version DESC, ticket_id DESC LIMIT 1",
            (report_id,),
        ).fetchone()

    def active_batch_id_for_ticket(self, ticket_row: sqlite3.Row,
                                   issuance: sqlite3.Row) -> str:
        """Resolve the batch to display for a ticket at an issuance time.

        If the ticket's original batch was replaced by a newer batch whose
        replacement export was received by the issuance time, follow the
        replacement chain.  Primary ticket keys are unaffected.
        """
        batch_id = ticket_row["batch_id"]
        seen = set()
        while batch_id and batch_id not in seen:
            seen.add(batch_id)
            batch = self.conn.execute(
                "SELECT * FROM batches WHERE batch_id=?", (batch_id,)
            ).fetchone()
            if batch is None or not batch["replaced_by"]:
                break
            replacement = self.conn.execute(
                "SELECT * FROM batches WHERE batch_id=?",
                (batch["replaced_by"],),
            ).fetchone()
            if (replacement is None
                    or replacement["received_at"] > issuance["issued_at"]):
                break
            batch_id = replacement["batch_id"]
        return batch_id

    # ---- aggregation ----------------------------------------------------

    def aggregates(self, issuance_id: str) -> dict[tuple[str, str, str], Aggregate]:
        """Aggregate the issued scope by station/date/round and total.

        Only explicit scope members are read, and each member is a unique
        canonical ticket (duplicate ingest rows never registered twice).
        """
        result: dict[tuple[str, str, str], Aggregate] = {}

        def add(station_id: str, day: str, scope: str, qty: float,
                 ticket_id: str) -> None:
            key = (station_id, day, scope)
            agg = result.get(key)
            if agg is None:
                agg = Aggregate(station_id, day, scope, 0.0)
                result[key] = agg
            agg.quantity += qty
            agg.ticket_ids.append(ticket_id)

        for row in self.tickets_in_scope(issuance_id):
            day = row["business_date"]
            add(row["station_id"], day, SCOPE_ALL, row["quantity"], row["ticket_id"])
            if row["round"] == ROUND_MORNING:
                add(row["station_id"], day, SCOPE_MORNING, row["quantity"],
                    row["ticket_id"])
            elif row["round"] == ROUND_SHIFT_END:
                add(row["station_id"], day, SCOPE_END, row["quantity"],
                    row["ticket_id"])
        return result

    def evidence_tickets(self, issuance_id: str, station_id: str,
                         business_date: Optional[str], scope: str) -> list[sqlite3.Row]:
        rows = self.tickets_in_scope(issuance_id)
        out = []
        for row in rows:
            if row["station_id"] != station_id:
                continue
            if business_date is not None and row["business_date"] != business_date:
                continue
            if scope == SCOPE_MORNING and row["round"] != ROUND_MORNING:
                continue
            if scope == SCOPE_END and row["round"] != ROUND_SHIFT_END:
                continue
            out.append(row)
        return out

    def covered_station_ids(self, issuance_id: str) -> list[str]:
        rows = self.conn.execute(
            "SELECT DISTINCT t.station_id FROM tickets t "
            "JOIN scope_members s ON s.ticket_id=t.ticket_id "
            "WHERE s.issuance_id=? ORDER BY t.station_id",
            (issuance_id,),
        ).fetchall()
        return [r["station_id"] for r in rows]

    def covered_dates(self, issuance_id: str) -> list[str]:
        rows = self.conn.execute(
            "SELECT DISTINCT t.business_date FROM tickets t "
            "JOIN scope_members s ON s.ticket_id=t.ticket_id "
            "WHERE s.issuance_id=? ORDER BY t.business_date",
            (issuance_id,),
        ).fetchall()
        return [r["business_date"] for r in rows]

    # ---- incremental correction ----------------------------------------

    def apply_single_station_correction(self, event_id: str, report_id: str,
                                        new_ticket_id: str, new_version: int,
                                        new_date: str, new_quantity: float,
                                        new_dedupe_key: str, new_batch_id: str,
                                        applied_at: str, reason: str) -> Ticket:
        """Apply a late correction touching exactly one report/station.

        Runs in one transaction and only reads/writes the report's own
        ticket chain and the correction event.  Aggregate tables are
        derived on demand from indexed scope rows, so no unrelated chart
        data or historical tickets are revisited.
        """
        old = self.current_ticket_of_report(report_id)
        if old is None:
            raise KeyError(f"unknown report_id {report_id!r}")
        if old["ticket_id"] == new_ticket_id:
            raise ValueError("new ticket id must differ from the current one")

        new_ticket = Ticket(
            ticket_id=new_ticket_id,
            report_id=report_id,
            version=new_version,
            correction_of=old["ticket_id"],
            status="issued",
            station_id=old["station_id"],
            batch_id=new_batch_id,
            source_id=old["source_id"],
            source_name=old["source_name"],
            round=old["round"],
            business_date=new_date,
            quantity=new_quantity,
            dedupe_key=new_dedupe_key,
            received_at=applied_at,
            introduced_in="V4-LATE",
        )
        with self.transaction():
            self.conn.execute(
                "UPDATE tickets SET status='superseded' WHERE ticket_id=?",
                (old["ticket_id"],),
            )
            self.register_ticket(new_ticket)
            self.record_correction_event(
                event_id, report_id, old["ticket_id"], new_ticket_id,
                applied_at, reason,
            )
        return new_ticket

    def trace_summary(self) -> dict[str, Any]:
        """Classify the recorded SQL trace for the incremental audit."""
        statements = self.query_trace
        ticket_selects = [s for s in statements
                          if s.upper().startswith("SELECT") and "TICKETS" in s.upper()]
        full_ticket_scans = [
            s for s in ticket_selects
            if "WHERE" not in s.upper() and "TICKETS" in s.upper()
        ]
        station_predicated = [
            s for s in ticket_selects if "STATION_ID" in s.upper()
        ]
        return {
            "statements": len(statements),
            "ticket_selects": len(ticket_selects),
            "ticket_selects_with_station_predicate": len(station_predicated),
            "full_ticket_table_scans": len(full_ticket_scans),
            "full_scan_samples": full_ticket_scans[:5],
            "ticket_select_samples": ticket_selects[:12],
        }
