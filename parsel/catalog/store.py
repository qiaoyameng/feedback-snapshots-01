from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Self

from parsel.catalog.model import (
    BLOCKED_STATUSES,
    GAP_STATUSES,
    BranchSpec,
    BranchStatus,
    FetchOutcome,
    Gap,
    IncompleteListError,
    Manifest,
    PageMeta,
    PlannedBranch,
    ProductRecord,
    RefetchPlan,
    RequestTicket,
    SuccessorEdge,
    canonical_request,
    fingerprint,
    params_fingerprint,
    request_key,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

SCHEMA = """
CREATE TABLE IF NOT EXISTS responses (
    request_key TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    params_json TEXT NOT NULL,
    status INTEGER NOT NULL,
    content_type TEXT,
    body_hash TEXT NOT NULL,
    body_len INTEGER NOT NULL,
    raw_path TEXT NOT NULL,
    received_at TEXT NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS response_contexts (
    request_key TEXT NOT NULL,
    context_key TEXT NOT NULL,
    received_at TEXT NOT NULL,
    PRIMARY KEY (request_key, context_key)
);
CREATE TABLE IF NOT EXISTS tickets (
    ticket_id TEXT PRIMARY KEY,
    catalog TEXT NOT NULL,
    issue TEXT NOT NULL,
    branch_id TEXT NOT NULL,
    request_key TEXT NOT NULL,
    url TEXT NOT NULL,
    params_json TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    received_at TEXT
);
CREATE TABLE IF NOT EXISTS issues (
    catalog TEXT NOT NULL,
    issue TEXT NOT NULL,
    index_request_key TEXT NOT NULL,
    index_hash TEXT NOT NULL,
    declared_at TEXT NOT NULL,
    superseded_at TEXT,
    PRIMARY KEY (catalog, issue)
);
CREATE TABLE IF NOT EXISTS branches (
    catalog TEXT NOT NULL,
    issue TEXT NOT NULL,
    branch_id TEXT NOT NULL,
    column_name TEXT NOT NULL,
    url TEXT NOT NULL,
    params_json TEXT NOT NULL,
    params_fp TEXT NOT NULL,
    face TEXT NOT NULL,
    status TEXT NOT NULL,
    detail TEXT,
    declared_at TEXT NOT NULL,
    closed_at TEXT,
    PRIMARY KEY (catalog, issue, branch_id)
);
CREATE TABLE IF NOT EXISTS records (
    record_id TEXT PRIMARY KEY,
    catalog TEXT NOT NULL,
    issue TEXT NOT NULL,
    branch_id TEXT NOT NULL,
    sku TEXT NOT NULL,
    position INTEGER NOT NULL,
    fields_json TEXT NOT NULL,
    page_hash TEXT NOT NULL,
    url TEXT NOT NULL,
    raw_path TEXT NOT NULL,
    rule_json TEXT NOT NULL,
    received_at TEXT NOT NULL,
    UNIQUE (catalog, issue, branch_id, sku, position, page_hash)
);
CREATE TABLE IF NOT EXISTS edges (
    edge_key TEXT PRIMARY KEY,
    catalog TEXT NOT NULL,
    issue TEXT NOT NULL,
    branch_id TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    source_url TEXT NOT NULL,
    successor_url TEXT,
    successor_key TEXT,
    params_fp TEXT NOT NULL,
    rule TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    UNIQUE (catalog, issue, branch_id, source_hash)
);
CREATE TABLE IF NOT EXISTS visits (
    catalog TEXT NOT NULL,
    issue TEXT NOT NULL,
    branch_id TEXT NOT NULL,
    request_key TEXT NOT NULL,
    body_hash TEXT NOT NULL,
    consumed_at TEXT NOT NULL,
    PRIMARY KEY (catalog, issue, branch_id, request_key)
);
CREATE TABLE IF NOT EXISTS manifests (
    catalog TEXT NOT NULL,
    issue TEXT NOT NULL,
    published_at TEXT NOT NULL,
    path TEXT NOT NULL,
    record_count INTEGER NOT NULL,
    records_sha256 TEXT NOT NULL,
    PRIMARY KEY (catalog, issue, published_at)
);
"""


class ResponseConflict(RuntimeError):
    """The same request key is already stored with different bytes."""


def utcnow() -> str:
    return datetime.now(UTC).isoformat()


class CatalogStore:
    """Durable, idempotent offline state for catalog collection runs.

    Every mutating method is safe to call twice: replaying the same event
    never produces a second record or edge row.
    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.state_dir = self.root / "state"
        self.raw_dir = self.root / "raw"
        self.publish_dir = self.root / "published"
        self.journal_path = self.root / "journal" / "events.jsonl"
        for directory in (
            self.state_dir,
            self.raw_dir,
            self.publish_dir,
            self.journal_path.parent,
        ):
            directory.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "catalog.db"
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ journal
    def journal(self, event: str, payload: Mapping[str, object]) -> None:
        line = json.dumps(
            {"ts": utcnow(), "event": event, "payload": dict(payload)},
            ensure_ascii=False,
            sort_keys=True,
        )
        with self.journal_path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
            handle.flush()

    def read_journal(self) -> list[dict]:
        if not self.journal_path.exists():
            return []
        with self.journal_path.open(encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    # ------------------------------------------------------------------ tickets
    def issue_ticket(
        self,
        catalog: str,
        issue: str,
        branch_id: str,
        url: str,
        params: Mapping[str, str],
        *,
        attempt: int = 1,
        kind: str = "successor",
        now: str | None = None,
    ) -> RequestTicket:
        stamp = now or utcnow()
        key = request_key(url, params)
        ticket_id = (
            "t_" + fingerprint(f"{catalog}|{issue}|{branch_id}|{key}|{attempt}")[:16]
        )
        with self.conn:
            self.conn.execute(
                "INSERT OR IGNORE INTO tickets VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    ticket_id,
                    catalog,
                    issue,
                    branch_id,
                    key,
                    url,
                    json.dumps(dict(params), sort_keys=True),
                    attempt,
                    kind,
                    "issued",
                    stamp,
                    None,
                ),
            )
        self.journal(
            "ticket",
            {
                "ticket_id": ticket_id,
                "catalog": catalog,
                "issue": issue,
                "branch_id": branch_id,
                "request_key": key,
                "attempt": attempt,
                "kind": kind,
            },
        )
        return RequestTicket(
            ticket_id=ticket_id,
            catalog=catalog,
            issue=issue,
            branch_id=branch_id,
            request_key=key,
            url=url,
            params=dict(params),
            attempt=attempt,
            kind=kind,
        )

    def get_ticket(self, ticket_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM tickets WHERE ticket_id=?", (ticket_id,)
        ).fetchone()

    def fail_ticket(
        self, ticket_id: str, error: str, *, now: str | None = None
    ) -> None:
        stamp = now or utcnow()
        with self.conn:
            self.conn.execute(
                "UPDATE tickets SET status='failed', received_at=? WHERE ticket_id=?",
                (stamp, ticket_id),
            )
        self.journal("fetch_failed", {"ticket_id": ticket_id, "error": error})

    def open_tickets(
        self, catalog: str | None = None, issue: str | None = None
    ) -> list[sqlite3.Row]:
        clauses, values = [], []
        if catalog is not None:
            clauses.append("catalog=?")
            values.append(catalog)
        if issue is not None:
            clauses.append("issue=?")
            values.append(issue)
        where = (" AND " + " AND ".join(clauses)) if clauses else ""
        return list(
            self.conn.execute(
                f"SELECT * FROM tickets WHERE status='issued'{where} "  # noqa: S608
                "ORDER BY created_at, ticket_id",
                values,
            )
        )

    def failed_tickets(
        self, catalog: str | None = None, issue: str | None = None
    ) -> list[sqlite3.Row]:
        clauses, values = [], []
        if catalog is not None:
            clauses.append("catalog=?")
            values.append(catalog)
        if issue is not None:
            clauses.append("issue=?")
            values.append(issue)
        where = (" AND " + " AND ".join(clauses)) if clauses else ""
        return list(
            self.conn.execute(
                f"SELECT * FROM tickets WHERE status='failed'{where} "  # noqa: S608
                "ORDER BY created_at, ticket_id",
                values,
            )
        )

    # ------------------------------------------------------------------ responses
    def raw_path_for(self, body_hash: str) -> Path:
        return self.raw_dir / body_hash[:2] / f"{body_hash}.bin"

    def save_response(
        self,
        ticket: RequestTicket,
        outcome: FetchOutcome,
        *,
        now: str | None = None,
    ) -> PageMeta:
        """Persist one actual response; shared requests land only once."""
        stamp = now or utcnow()
        if not outcome.ok:
            with self.conn:
                self.conn.execute(
                    "UPDATE tickets SET status='failed', received_at=? "
                    "WHERE ticket_id=?",
                    (stamp, ticket.ticket_id),
                )
            self.journal(
                "fetch_failed",
                {"ticket_id": ticket.ticket_id, "error": outcome.error},
            )
            raise ValueError(f"ticket {ticket.ticket_id} failed: {outcome.error}")

        body_hash = hashlib.sha256(outcome.body).hexdigest()
        raw_path = self.raw_path_for(body_hash)
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        if not raw_path.exists():
            raw_path.write_bytes(outcome.body)

        key = ticket.request_key
        with self.conn:
            existing = self.conn.execute(
                "SELECT body_hash FROM responses WHERE request_key=?", (key,)
            ).fetchone()
            if existing is not None and existing["body_hash"] != body_hash:
                raise ResponseConflict(
                    f"{key} stored as {existing['body_hash'][:12]}, "
                    f"got {body_hash[:12]}"
                )
            self.conn.execute(
                "INSERT OR IGNORE INTO responses VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    key,
                    ticket.url,
                    json.dumps(dict(ticket.params), sort_keys=True),
                    outcome.status,
                    outcome.content_type,
                    body_hash,
                    len(outcome.body),
                    str(raw_path),
                    stamp,
                    ticket.attempt,
                ),
            )
            context_key = (
                f"{ticket.catalog}/{ticket.issue}/{ticket.branch_id}/"
                f"attempt-{ticket.attempt}"
            )
            self.conn.execute(
                "INSERT OR IGNORE INTO response_contexts VALUES (?,?,?)",
                (key, context_key, stamp),
            )
            self.conn.execute(
                "UPDATE tickets SET status='received', received_at=? WHERE ticket_id=?",
                (stamp, ticket.ticket_id),
            )
        self.journal(
            "response",
            {
                "ticket_id": ticket.ticket_id,
                "request_key": key,
                "body_hash": body_hash,
                "catalog": ticket.catalog,
                "issue": ticket.issue,
                "branch_id": ticket.branch_id,
            },
        )
        return PageMeta(
            body_hash=body_hash,
            request_key=key,
            url=ticket.url,
            params=dict(ticket.params),
            status=outcome.status,
            content_type=outcome.content_type,
            raw_path=str(raw_path),
        )

    def get_response(self, request_key: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM responses WHERE request_key=?", (request_key,)
        ).fetchone()

    def response_body(self, request_key: str) -> bytes:
        row = self.get_response(request_key)
        if row is None:
            raise KeyError(request_key)
        return Path(row["raw_path"]).read_bytes()

    def list_responses(self) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                "SELECT * FROM responses ORDER BY received_at, request_key"
            )
        )

    def contexts_for(self, request_key: str) -> list[str]:
        return [
            row["context_key"]
            for row in self.conn.execute(
                "SELECT context_key FROM response_contexts WHERE request_key=? "
                "ORDER BY context_key",
                (request_key,),
            )
        ]

    # ------------------------------------------------------------------ issues
    def declare_issue(
        self,
        catalog: str,
        issue: str,
        index_request_key: str,
        index_hash: str,
        branches: Sequence[BranchSpec],
        *,
        now: str | None = None,
    ) -> None:
        stamp = now or utcnow()
        with self.conn:
            self.conn.execute(
                "INSERT OR IGNORE INTO issues VALUES (?,?,?,?,?,?)",
                (catalog, issue, index_request_key, index_hash, stamp, None),
            )
            for branch in branches:
                self.conn.execute(
                    "INSERT OR IGNORE INTO branches VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        catalog,
                        issue,
                        branch.branch_id,
                        branch.column,
                        branch.url,
                        json.dumps(dict(branch.params), sort_keys=True),
                        params_fingerprint(branch.params),
                        branch.face,
                        BranchStatus.OPEN.value,
                        None,
                        stamp,
                        None,
                    ),
                )
        self.journal(
            "declare_issue",
            {
                "catalog": catalog,
                "issue": issue,
                "index_request_key": index_request_key,
                "branches": [b.branch_id for b in branches],
            },
        )

    def supersede_issue(
        self, catalog: str, issue: str, *, now: str | None = None
    ) -> None:
        stamp = now or utcnow()
        with self.conn:
            self.conn.execute(
                "UPDATE issues SET superseded_at=? WHERE catalog=? AND issue=?",
                (stamp, catalog, issue),
            )
        self.journal("supersede", {"catalog": catalog, "issue": issue})

    def get_branches(self, catalog: str, issue: str) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                "SELECT * FROM branches WHERE catalog=? AND issue=? ORDER BY branch_id",
                (catalog, issue),
            )
        )

    def get_branch(
        self, catalog: str, issue: str, branch_id: str
    ) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM branches WHERE catalog=? AND issue=? AND branch_id=?",
            (catalog, issue, branch_id),
        ).fetchone()

    def set_branch_status(
        self,
        catalog: str,
        issue: str,
        branch_id: str,
        status: BranchStatus,
        detail: str | None = None,
        *,
        now: str | None = None,
    ) -> None:
        stamp = now or utcnow()
        with self.conn:
            self.conn.execute(
                "UPDATE branches SET status=?, detail=?, closed_at=? "
                "WHERE catalog=? AND issue=? AND branch_id=?",
                (
                    status.value,
                    detail,
                    stamp
                    if status in GAP_STATUSES or status == BranchStatus.TERMINATED
                    else None,
                    catalog,
                    issue,
                    branch_id,
                ),
            )

    # ------------------------------------------------------------------ visits / records / edges
    def mark_visit(
        self,
        catalog: str,
        issue: str,
        branch_id: str,
        page: PageMeta,
        *,
        now: str | None = None,
    ) -> None:
        stamp = now or utcnow()
        with self.conn:
            self.conn.execute(
                "INSERT OR IGNORE INTO visits VALUES (?,?,?,?,?,?)",
                (
                    catalog,
                    issue,
                    branch_id,
                    page.request_key,
                    page.body_hash,
                    stamp,
                ),
            )

    def record_products(
        self,
        catalog: str,
        issue: str,
        branch_id: str,
        page: PageMeta,
        products,
        rule: Mapping[str, str],
        *,
        now: str | None = None,
    ) -> list[ProductRecord]:
        stamp = now or utcnow()
        written: list[ProductRecord] = []
        with self.conn:
            for product in products:
                record_id = (
                    "r_"
                    + fingerprint(
                        "|".join(
                            (
                                catalog,
                                issue,
                                branch_id,
                                page.body_hash,
                                product.sku,
                                str(product.position),
                            )
                        )
                    )[:16]
                )
                cursor = self.conn.execute(
                    "INSERT OR IGNORE INTO records VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        record_id,
                        catalog,
                        issue,
                        branch_id,
                        product.sku,
                        product.position,
                        json.dumps(dict(product.fields), sort_keys=True),
                        page.body_hash,
                        page.url,
                        page.raw_path,
                        json.dumps(dict(rule), sort_keys=True),
                        stamp,
                    ),
                )
                if cursor.rowcount:
                    written.append(
                        ProductRecord(
                            record_id=record_id,
                            catalog=catalog,
                            issue=issue,
                            branch_id=branch_id,
                            sku=product.sku,
                            position=product.position,
                            fields=dict(product.fields),
                            page_hash=page.body_hash,
                            url=page.url,
                            raw_path=page.raw_path,
                            rule=dict(rule),
                            received_at=stamp,
                        )
                    )
        return written

    def record_successor(
        self,
        catalog: str,
        issue: str,
        branch_id: str,
        page: PageMeta,
        successor_url: str | None,
        rule: str,
        *,
        now: str | None = None,
    ) -> SuccessorEdge:
        stamp = now or utcnow()
        successor_key = canonical_request(successor_url) if successor_url else None
        edge_key = (
            "e_" + fingerprint(f"{catalog}|{issue}|{branch_id}|{page.body_hash}")[:16]
        )
        params_fp = params_fingerprint(page.params)
        with self.conn:
            self.conn.execute(
                "INSERT OR IGNORE INTO edges VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    edge_key,
                    catalog,
                    issue,
                    branch_id,
                    page.body_hash,
                    page.url,
                    successor_url,
                    successor_key,
                    params_fp,
                    rule,
                    stamp,
                ),
            )
        return SuccessorEdge(
            edge_key=edge_key,
            catalog=catalog,
            issue=issue,
            branch_id=branch_id,
            source_hash=page.body_hash,
            source_url=page.url,
            successor_url=successor_url,
            successor_key=successor_key,
            params_fingerprint=params_fp,
            rule=rule,
            recorded_at=stamp,
        )

    def has_edge(
        self, catalog: str, issue: str, branch_id: str, body_hash: str
    ) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM edges WHERE catalog=? AND issue=? AND branch_id=? "
            "AND source_hash=?",
            (catalog, issue, branch_id, body_hash),
        ).fetchone()
        return row is not None

    def edges_for(self, catalog: str, issue: str, branch_id: str) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                "SELECT * FROM edges WHERE catalog=? AND issue=? AND branch_id=? "
                "ORDER BY recorded_at",
                (catalog, issue, branch_id),
            )
        )

    def records_for(self, catalog: str, issue: str) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                "SELECT * FROM records WHERE catalog=? AND issue=? "
                "ORDER BY branch_id, position",
                (catalog, issue),
            )
        )

    # ------------------------------------------------------------------ recovery
    def pending_interpretations(self, catalog: str, issue: str) -> list[dict]:
        """Visits whose successor edge was never recorded (crash between
        saving the response and interpreting it for this catalog)."""
        rows = self.conn.execute(
            """
            SELECT v.branch_id, v.request_key, v.body_hash, v.consumed_at
            FROM visits v
            JOIN branches b
              ON b.catalog=v.catalog AND b.issue=v.issue AND b.branch_id=v.branch_id
            WHERE v.catalog=? AND v.issue=?
              AND NOT EXISTS (
                  SELECT 1 FROM edges e
                  WHERE e.catalog=v.catalog AND e.issue=v.issue
                    AND e.branch_id=v.branch_id AND e.source_hash=v.body_hash
              )
            ORDER BY v.consumed_at
            """,
            (catalog, issue),
        ).fetchall()
        pending = []
        for row in rows:
            response = self.get_response(row["request_key"])
            pending.append(
                {
                    "branch_id": row["branch_id"],
                    "request_key": row["request_key"],
                    "body_hash": row["body_hash"],
                    "url": response["url"],
                    "content_type": response["content_type"],
                    "raw_path": response["raw_path"],
                }
            )
        return pending

    # ------------------------------------------------------------------ reuse plan
    def reuse_plan(self, branches: Sequence[BranchSpec]) -> RefetchPlan:
        """Split a freshly indexed issue into reusable vs must-refetch branches.

        Reuse requires the exact request (URL + pagination params) to have a
        stored response; changed parameters or an added branch force refetch.
        """
        reusable: list[PlannedBranch] = []
        refetch: list[PlannedBranch] = []
        for branch in branches:
            key = branch.request_key
            response = self.get_response(key)
            if response is None:
                refetch.append(
                    PlannedBranch(
                        branch=branch,
                        request_key=key,
                        reason="no stored response for this URL/parameter set",
                        matched_hash=None,
                    )
                )
                continue
            reusable.append(
                PlannedBranch(
                    branch=branch,
                    request_key=key,
                    reason="identical request parameters; stored bytes reused",
                    matched_hash=response["body_hash"],
                )
            )
        return RefetchPlan(reusable=tuple(reusable), refetch=tuple(refetch))

    # ------------------------------------------------------------------ gaps / publish
    def _branch_chain(self, catalog: str, issue: str, branch_id: str) -> list[str]:
        return [
            row["request_key"]
            for row in self.conn.execute(
                "SELECT request_key FROM visits WHERE catalog=? AND issue=? "
                "AND branch_id=? ORDER BY consumed_at",
                (catalog, issue, branch_id),
            )
        ]

    def gaps(self, catalog: str, issue: str) -> list[Gap]:
        gaps: list[Gap] = []
        for branch in self.get_branches(catalog, issue):
            status = BranchStatus(branch["status"])
            if status in GAP_STATUSES:
                chain = (
                    self._branch_chain(catalog, issue, branch["branch_id"])
                    if status == BranchStatus.CYCLE
                    else []
                )
                gaps.append(
                    Gap(
                        kind=status.value,
                        catalog=catalog,
                        issue=issue,
                        branch_id=branch["branch_id"],
                        url=branch["url"],
                        detail=branch["detail"] or "",
                        chain=tuple(chain),
                    )
                )
                continue
            if status in BLOCKED_STATUSES:
                pending = [
                    item
                    for item in self.pending_interpretations(catalog, issue)
                    if item["branch_id"] == branch["branch_id"]
                ]
                detail = (
                    "saved response awaiting interpretation"
                    if pending
                    else "branch never reached a terminating page"
                )
                gaps.append(
                    Gap(
                        kind="unfinished",
                        catalog=catalog,
                        issue=issue,
                        branch_id=branch["branch_id"],
                        url=branch["url"],
                        detail=detail,
                    )
                )
        return gaps

    def is_complete(self, catalog: str, issue: str) -> bool:
        return not self.gaps(catalog, issue)

    def publish(self, catalog: str, issue: str, *, now: str | None = None) -> Manifest:
        """Publish only when every declared branch has termination evidence."""
        gaps = self.gaps(catalog, issue)
        if gaps:
            raise IncompleteListError(catalog, issue, gaps)

        stamp = now or utcnow()
        rows = self.records_for(catalog, issue)
        record_ids = [row["record_id"] for row in rows]
        digest = hashlib.sha256("\n".join(record_ids).encode("utf-8")).hexdigest()
        branch_rows = self.get_branches(catalog, issue)
        pages = [
            row["request_key"]
            for row in self.conn.execute(
                "SELECT DISTINCT request_key FROM visits WHERE catalog=? AND issue=? "
                "ORDER BY request_key",
                (catalog, issue),
            )
        ]
        issue_dir = self.publish_dir / catalog / issue
        issue_dir.mkdir(parents=True, exist_ok=True)
        manifest_path = issue_dir / "manifest.json"
        payload = {
            "catalog": catalog,
            "issue": issue,
            "published_at": stamp,
            "record_count": len(rows),
            "records_sha256": digest,
            "branches": [
                {
                    "branch_id": row["branch_id"],
                    "column": row["column_name"],
                    "face": row["face"],
                    "status": row["status"],
                    "detail": row["detail"],
                }
                for row in branch_rows
            ],
            "pages": pages,
            "record_ids": record_ids,
        }
        manifest_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO manifests VALUES (?,?,?,?,?,?)",
                (
                    catalog,
                    issue,
                    stamp,
                    str(manifest_path),
                    len(rows),
                    digest,
                ),
            )
        self.journal(
            "publish",
            {
                "catalog": catalog,
                "issue": issue,
                "record_count": len(rows),
                "manifest": str(manifest_path),
            },
        )
        return Manifest(
            catalog=catalog,
            issue=issue,
            published_at=stamp,
            branches=tuple(payload["branches"]),
            record_count=len(rows),
            record_ids=tuple(record_ids),
            records_sha256=digest,
            pages=tuple(pages),
        )

    def published(self, catalog: str, issue: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM manifests WHERE catalog=? AND issue=? "
            "ORDER BY published_at DESC LIMIT 1",
            (catalog, issue),
        ).fetchone()

    # ------------------------------------------------------------------ verification
    def verify(self) -> dict:
        """Re-check hashes and referential integrity of the offline archive."""
        problems: list[str] = []
        for row in self.list_responses():
            path = Path(row["raw_path"])
            if not path.exists():
                problems.append(f"missing raw blob: {row['request_key']}")
                continue
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if digest != row["body_hash"]:
                problems.append(f"hash mismatch: {row['request_key']}")
        for table, column in (
            ("records", "page_hash"),
            ("edges", "source_hash"),
            ("visits", "body_hash"),
        ):
            for row in self.conn.execute(
                f"SELECT DISTINCT {column} AS h FROM {table}"  # noqa: S608
            ):
                found = self.conn.execute(
                    "SELECT 1 FROM responses WHERE body_hash=?", (row["h"],)
                ).fetchone()
                if found is None:
                    problems.append(
                        f"{table} references unknown body hash {row['h'][:12]}"
                    )
        for row in self.conn.execute("SELECT * FROM manifests"):
            path = Path(row["path"])
            if not path.exists():
                problems.append(f"missing manifest file: {row['path']}")
                continue
            payload = json.loads(path.read_text(encoding="utf-8"))
            if payload["records_sha256"] != row["records_sha256"]:
                problems.append(f"manifest digest mismatch: {row['path']}")
        return {"ok": not problems, "problems": problems}
