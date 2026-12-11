"""Durable source receipts with transactional official confirmations."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

import aiosqlite

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
ARTIFACT_SCHEMA = "quality-confirmation/v1"


class LedgerError(Exception):
    """Base class for ledger errors."""


class ReceiptConflict(LedgerError):
    """A request id or receipt id was reused with different data."""


class ConfirmationConflict(LedgerError):
    """A product period already has an official confirmation."""


class ArtifactMismatch(AssertionError):
    """A statement artifact does not match the live database."""


class _SimulatedRollback(Exception):
    pass


@dataclass(frozen=True)
class PostingResult:
    receipt_id: str
    product: str
    period: str
    value: int
    issuer: str
    applied: bool
    committed: bool
    attempt_id: str
    detail: str

    @property
    def status(self) -> str:
        return "committed" if self.committed else "rolled_back"


def _stamp(value: Optional[Any] = None) -> str:
    if value is None:
        return datetime.now(timezone.utc).isoformat()
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()
    return str(value)


class ConfirmationLedger:
    """A small audit ledger for quality confirmation quantities.

    Source receipts are committed on their own before any official posting.
    Official rows therefore never become the only record of an input, and an
    official row always points back to the exact receipt that produced it.
    """

    def __init__(self, connection: aiosqlite.Connection, path: str) -> None:
        self._conn = connection
        self.path = path
        self._savepoint_seq = 0

    @classmethod
    async def open(cls, path: Any, *, timeout: float = 5.0) -> "ConfirmationLedger":
        connection = await aiosqlite.connect(
            str(path), isolation_level=None, timeout=timeout
        )
        connection.row_factory = aiosqlite.Row
        await connection.execute("PRAGMA foreign_keys = ON")
        await connection.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
        ledger = cls(connection, str(path))
        await ledger.initialize()
        return ledger

    async def __aenter__(self) -> "ConfirmationLedger":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    async def close(self) -> None:
        await self._conn.close()

    async def initialize(self) -> None:
        await self._conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))

    async def _execute(self, sql: str, parameters: Sequence[Any] = ()) -> None:
        async with self._conn.execute(sql, parameters) as cursor:
            await cursor.close()

    async def _rows(
        self, sql: str, parameters: Sequence[Any] = ()
    ) -> list[dict[str, Any]]:
        async with self._conn.execute(sql, parameters) as cursor:
            rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def _one(
        self, sql: str, parameters: Sequence[Any] = ()
    ) -> Optional[dict[str, Any]]:
        rows = await self._rows(sql, parameters)
        return rows[0] if rows else None

    async def _begin(self, *, immediate: bool = True) -> None:
        if self._conn.in_transaction:
            raise LedgerError("a transaction is already active")
        await self._execute("BEGIN IMMEDIATE" if immediate else "BEGIN")

    async def begin(self, *, immediate: bool = True) -> None:
        """Start an outer transaction for callers that stage postings manually."""

        await self._begin(immediate=immediate)

    async def _commit(self) -> None:
        if self._conn.in_transaction:
            await self._execute("COMMIT")

    async def commit(self) -> None:
        await self._commit()

    async def _rollback(self) -> None:
        if self._conn.in_transaction:
            await self._execute("ROLLBACK")

    async def rollback(self) -> None:
        await self._rollback()

    @staticmethod
    def _savepoint_name(name: str) -> str:
        if not name or not name.replace("_", "").isalnum():
            raise ValueError(f"invalid savepoint name {name!r}")
        return name

    async def savepoint(self, name: str) -> None:
        await self._execute(f"SAVEPOINT {self._savepoint_name(name)}")

    async def release_savepoint(self, name: str) -> None:
        await self._execute(f"RELEASE {self._savepoint_name(name)}")

    async def rollback_to_savepoint(self, name: str) -> None:
        await self._execute(f"ROLLBACK TO {self._savepoint_name(name)}")

    async def _source_detail(self, receipt_id: str) -> dict[str, Any]:
        lines = await self._rows(
            """
            SELECT line_no, metric, amount
            FROM measurement_line
            WHERE receipt_id = ?
            ORDER BY line_no
            """,
            (receipt_id,),
        )
        if lines:
            return {"kind": "measurement", "lines": lines}

        ticket = await self._one(
            """
            SELECT ticket_no, reviewer, reason, approved_value
            FROM manual_ticket
            WHERE receipt_id = ?
            """,
            (receipt_id,),
        )
        if ticket:
            return {"kind": "manual", "ticket": ticket}
        return {"kind": "unknown"}

    async def _receipt_by_request_id(
        self, request_id: str
    ) -> Optional[dict[str, Any]]:
        return await self._one(
            "SELECT * FROM source_receipt WHERE request_id = ?", (request_id,)
        )

    @staticmethod
    def _same_receipt(
        existing: dict[str, Any],
        *,
        product: str,
        period: str,
        kind: str,
        value: int,
        issuer: str,
    ) -> bool:
        return (
            existing["product"] == product
            and existing["period"] == period
            and existing["kind"] == kind
            and existing["value"] == value
            and existing["issuer"] == issuer
        )

    async def record_measurement(
        self,
        *,
        request_id: str,
        product: str,
        period: str,
        issuer: str,
        lines: Iterable[tuple[str, int]],
        received_at: Optional[Any] = None,
        receipt_id: Optional[str] = None,
        note: Optional[str] = None,
    ) -> str:
        """Persist a measurement receipt and its detail lines atomically."""

        normalized = [(str(metric), int(amount)) for metric, amount in lines]
        if not normalized:
            raise ValueError("measurement receipt requires at least one line")
        if any(amount <= 0 for _, amount in normalized):
            raise ValueError("measurement line amounts must be positive")
        value = sum(amount for _, amount in normalized)
        return await self._record_receipt(
            request_id=request_id,
            receipt_id=receipt_id or f"rcpt:{request_id}",
            product=product,
            period=period,
            kind="measurement",
            value=value,
            issuer=issuer,
            received_at=_stamp(received_at),
            note=note,
            lines=normalized,
        )

    async def record_manual(
        self,
        *,
        request_id: str,
        product: str,
        period: str,
        issuer: str,
        value: int,
        ticket_no: str,
        reviewer: str,
        reason: str,
        received_at: Optional[Any] = None,
        receipt_id: Optional[str] = None,
        note: Optional[str] = None,
    ) -> str:
        """Persist a human ticket and its approved value atomically."""

        value = int(value)
        if value <= 0:
            raise ValueError("manual confirmation value must be positive")
        return await self._record_receipt(
            request_id=request_id,
            receipt_id=receipt_id or f"rcpt:{request_id}",
            product=product,
            period=period,
            kind="manual",
            value=value,
            issuer=issuer,
            received_at=_stamp(received_at),
            note=note,
            manual={
                "ticket_no": ticket_no,
                "reviewer": reviewer,
                "reason": reason,
                "approved_value": value,
            },
        )

    async def _nested(self, body) -> None:
        """Run ``body`` in its own transaction or a nested savepoint."""

        if self._conn.in_transaction:
            self._savepoint_seq += 1
            name = f"receipt_{self._savepoint_seq}"
            await self.savepoint(name)
            try:
                await body()
            except BaseException:
                await self.rollback_to_savepoint(name)
                await self.release_savepoint(name)
                raise
            await self.release_savepoint(name)
            return

        await self._begin()
        try:
            await body()
        except BaseException:
            await self._rollback()
            raise
        await self._commit()

    async def _detail_matches(
        self,
        receipt_id: str,
        *,
        kind: str,
        lines: Optional[list[tuple[str, int]]],
        manual: Optional[dict[str, Any]],
    ) -> bool:
        source = await self._source_detail(receipt_id)
        if source["kind"] != kind:
            return False
        if kind == "measurement":
            expected = [
                {"line_no": index, "metric": metric, "amount": amount}
                for index, (metric, amount) in enumerate(lines or [], start=1)
            ]
            return source["lines"] == expected
        expected_ticket = {
            "ticket_no": manual["ticket_no"],
            "reviewer": manual["reviewer"],
            "reason": manual["reason"],
            "approved_value": manual["approved_value"],
        }
        return source["ticket"] == expected_ticket

    async def _record_receipt(
        self,
        *,
        request_id: str,
        receipt_id: str,
        product: str,
        period: str,
        kind: str,
        value: int,
        issuer: str,
        received_at: str,
        note: Optional[str],
        lines: Optional[list[tuple[str, int]]] = None,
        manual: Optional[dict[str, Any]] = None,
    ) -> str:
        existing = await self._receipt_by_request_id(request_id)
        if existing is not None:
            if not self._same_receipt(
                existing,
                product=product,
                period=period,
                kind=kind,
                value=value,
                issuer=issuer,
            ):
                raise ReceiptConflict(
                    f"request {request_id!r} already exists with different data"
                )
            if not await self._detail_matches(
                str(existing["receipt_id"]),
                kind=kind,
                lines=lines,
                manual=manual,
            ):
                raise ReceiptConflict(
                    f"request {request_id!r} already exists with different detail"
                )
            return str(existing["receipt_id"])

        async def insert() -> None:
            await self._execute(
                """
                INSERT INTO source_receipt (
                    receipt_id, request_id, product, period, kind,
                    value, issuer, received_at, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt_id,
                    request_id,
                    product,
                    period,
                    kind,
                    value,
                    issuer,
                    received_at,
                    note,
                ),
            )
            if lines is not None:
                await self._conn.executemany(
                    """
                    INSERT INTO measurement_line (
                        receipt_id, line_no, metric, amount
                    ) VALUES (?, ?, ?, ?)
                    """,
                    [
                        (receipt_id, index, metric, amount)
                        for index, (metric, amount) in enumerate(lines, start=1)
                    ],
                )
            if manual is not None:
                await self._execute(
                    """
                    INSERT INTO manual_ticket (
                        receipt_id, ticket_no, reviewer, reason, approved_value
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        receipt_id,
                        manual["ticket_no"],
                        manual["reviewer"],
                        manual["reason"],
                        manual["approved_value"],
                    ),
                )

        await self._nested(insert)
        return receipt_id

    async def get_receipt(self, receipt_id: str) -> Optional[dict[str, Any]]:
        receipt = await self._one(
            "SELECT * FROM receipt_status WHERE receipt_id = ?", (receipt_id,)
        )
        if receipt is None:
            return None
        receipt["source"] = await self._source_detail(receipt_id)
        return receipt

    async def find_receipt(self, request_id: str) -> Optional[dict[str, Any]]:
        receipt = await self._one(
            "SELECT * FROM receipt_status WHERE request_id = ?", (request_id,)
        )
        if receipt is None:
            return None
        receipt["source"] = await self._source_detail(str(receipt["receipt_id"]))
        return receipt

    async def receipts(
        self, *, product: Optional[str] = None, period: Optional[str] = None
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        parameters: list[Any] = []
        if product is not None:
            clauses.append("product = ?")
            parameters.append(product)
        if period is not None:
            clauses.append("period = ?")
            parameters.append(period)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = await self._rows(
            f"""
            SELECT * FROM receipt_status
            {where}
            ORDER BY received_at, receipt_id
            """,
            parameters,
        )
        for row in rows:
            row["source"] = await self._source_detail(str(row["receipt_id"]))
        return rows

    async def official_rows(
        self,
        *,
        product: Optional[str] = None,
        period: Optional[str] = None,
        include_superseded: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        parameters: list[Any] = []
        if product is not None:
            clauses.append("o.product = ?")
            parameters.append(product)
        if period is not None:
            clauses.append("o.period = ?")
            parameters.append(period)
        if not include_superseded:
            clauses.append("o.superseded_at IS NULL")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = await self._rows(
            f"""
            SELECT
                o.confirmation_id,
                o.product,
                o.period,
                o.value,
                o.receipt_id,
                o.issuer,
                o.posted_at,
                o.superseded_at,
                r.request_id,
                r.kind,
                r.received_at,
                r.note
            FROM official_confirmation AS o
            JOIN source_receipt AS r ON r.receipt_id = o.receipt_id
            {where}
            ORDER BY o.product, o.period, o.confirmation_id
            """,
            parameters,
        )
        for row in rows:
            row["source"] = await self._source_detail(str(row["receipt_id"]))
        return rows

    async def official_history(
        self, product: str, period: str
    ) -> list[dict[str, Any]]:
        return await self.official_rows(
            product=product, period=period, include_superseded=True
        )

    async def official_row(
        self, product: str, period: str
    ) -> Optional[dict[str, Any]]:
        rows = await self.official_rows(product=product, period=period)
        return rows[0] if rows else None

    async def posting_attempts(
        self, receipt_id: Optional[str] = None
    ) -> list[dict[str, Any]]:
        if receipt_id is None:
            return await self._rows(
                """
                SELECT * FROM posting_attempt
                ORDER BY attempted_at, attempt_id
                """
            )
        return await self._rows(
            """
            SELECT * FROM posting_attempt
            WHERE receipt_id = ?
            ORDER BY attempted_at, attempt_id
            """,
            (receipt_id,),
        )

    async def _next_attempt_id(self, receipt_id: str) -> str:
        row = await self._one(
            "SELECT COUNT(*) AS n FROM posting_attempt WHERE receipt_id = ?",
            (receipt_id,),
        )
        count = int(row["n"]) if row is not None else 0
        return f"attempt:{receipt_id}:{count + 1}"

    async def _record_attempt(
        self,
        *,
        attempt_id: str,
        receipt_id: str,
        product: str,
        period: str,
        internal_result: str,
        outer_result: str,
        detail: str,
        attempted_at: str,
    ) -> None:
        await self._execute(
            """
            INSERT INTO posting_attempt (
                attempt_id, receipt_id, product, period,
                internal_result, outer_result, detail, attempted_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                attempt_id,
                receipt_id,
                product,
                period,
                internal_result,
                outer_result,
                detail,
                attempted_at,
            ),
        )

    async def post(
        self,
        receipt_id: str,
        *,
        replace_existing: bool = False,
        use_savepoint: bool = False,
        simulate_outer_rollback: bool = False,
        posted_at: Optional[Any] = None,
        attempted_at: Optional[Any] = None,
    ) -> PostingResult:
        """Post a receipt as the official confirmation for its period.

        With ``replace_existing`` the currently effective row is marked
        superseded in the same transaction that inserts its successor, so a
        rollback leaves the earlier version untouched.  A replacement takes
        effect immediately; it is not marked current until it commits.

        ``simulate_outer_rollback`` applies the official insert and then rolls
        back the whole transaction.  The durable receipt and an attempt record
        remain, while no new official row is committed.
        """

        receipt = await self.get_receipt(receipt_id)
        if receipt is None:
            raise LookupError(f"unknown receipt {receipt_id!r}")

        if receipt["status"] == "posted":
            return PostingResult(
                receipt_id=receipt_id,
                product=str(receipt["product"]),
                period=str(receipt["period"]),
                value=int(receipt["value"]),
                issuer=str(receipt["issuer"]),
                applied=True,
                committed=True,
                attempt_id="",
                detail="receipt is already the official source",
            )

        existing = await self.official_row(
            str(receipt["product"]), str(receipt["period"])
        )
        if existing is not None and not replace_existing:
            raise ConfirmationConflict(
                f"{receipt['product']} {receipt['period']} already has "
                f"official source {existing['receipt_id']}"
            )

        attempt_id = await self._next_attempt_id(receipt_id)
        applied = False
        committed = False
        detail = ""
        attempted_at = _stamp(attempted_at)
        supersede_at = _stamp(posted_at)

        await self._begin()
        try:
            if use_savepoint:
                await self._execute("SAVEPOINT official_posting")
            if existing is not None:
                await self._execute(
                    """
                    UPDATE official_confirmation
                    SET superseded_at = ?
                    WHERE confirmation_id = ?
                      AND superseded_at IS NULL
                    """,
                    (supersede_at, existing["confirmation_id"]),
                )
            await self._execute(
                """
                INSERT INTO official_confirmation (
                    product, period, value, receipt_id, issuer, posted_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt["product"],
                    receipt["period"],
                    receipt["value"],
                    receipt_id,
                    receipt["issuer"],
                    _stamp(posted_at),
                ),
            )
            applied = True
            if use_savepoint:
                await self._execute("RELEASE official_posting")
            if simulate_outer_rollback:
                raise _SimulatedRollback
            await self._commit()
            committed = True
            detail = (
                "official row committed"
                if existing is None
                else "official row committed; previous version superseded"
            )
        except _SimulatedRollback:
            await self._rollback()
            if use_savepoint:
                detail = (
                    "official insert succeeded and was released from its "
                    "savepoint, but the outer transaction rolled back"
                )
            else:
                detail = "official insert succeeded, but the transaction rolled back"
        except Exception as exc:
            await self._rollback()
            detail = f"official insert failed: {exc}"
            await self._record_attempt(
                attempt_id=attempt_id,
                receipt_id=receipt_id,
                product=str(receipt["product"]),
                period=str(receipt["period"]),
                internal_result="failed",
                outer_result="failed",
                detail=detail,
                attempted_at=attempted_at,
            )
            raise

        await self._record_attempt(
            attempt_id=attempt_id,
            receipt_id=receipt_id,
            product=str(receipt["product"]),
            period=str(receipt["period"]),
            internal_result="applied" if applied else "failed",
            outer_result="committed" if committed else "rolled_back",
            detail=detail,
            attempted_at=attempted_at,
        )
        return PostingResult(
            receipt_id=receipt_id,
            product=str(receipt["product"]),
            period=str(receipt["period"]),
            value=int(receipt["value"]),
            issuer=str(receipt["issuer"]),
            applied=applied,
            committed=committed,
            attempt_id=attempt_id,
            detail=detail,
        )

    async def totals(self) -> dict[str, int]:
        """Aggregate the three totals directly in SQL."""

        statement = await self._one(
            """
            SELECT COALESCE(SUM(value), 0) AS total
            FROM official_confirmation
            WHERE superseded_at IS NULL
            """
        )
        used = await self._one(
            """
            SELECT COALESCE(SUM(r.value), 0) AS total
            FROM official_confirmation AS o
            JOIN source_receipt AS r ON r.receipt_id = o.receipt_id
            WHERE o.superseded_at IS NULL
            """
        )
        queryable = await self._one(
            "SELECT COALESCE(SUM(value), 0) AS total FROM source_receipt"
        )
        return {
            "statement": int(statement["total"]),
            "used": int(used["total"]),
            "queryable": int(queryable["total"]),
        }

    async def snapshot(
        self, *, generated_at: Optional[Any] = None
    ) -> dict[str, Any]:
        """Build a statement artifact from committed rows only."""

        rows = await self.official_rows()
        receipts = await self.receipts()
        totals = await self.totals()
        used_ids = {str(row["receipt_id"]) for row in rows}
        used_receipts = [
            receipt for receipt in receipts if str(receipt["receipt_id"]) in used_ids
        ]
        statement_total = totals["statement"]
        used_total = totals["used"]
        queryable_total = totals["queryable"]

        checks = {
            "statement_total_matches_used_inputs": statement_total == used_total,
            "used_receipt_ids_match_statement": used_ids
            == {
                str(receipt["receipt_id"])
                for receipt in used_receipts
            },
            "used_inputs_exist": used_ids.issubset(
                {str(receipt["receipt_id"]) for receipt in receipts}
            ),
            "used_inputs_are_posted": all(
                receipt["status"] == "posted" for receipt in used_receipts
            ),
            "queryable_total_covers_used_inputs": queryable_total >= used_total,
            "unposted_inputs_are_not_used": all(
                receipt["receipt_id"] not in used_ids
                for receipt in receipts
                if receipt["status"] != "posted"
            ),
        }

        return {
            "schema": ARTIFACT_SCHEMA,
            "generated_at": _stamp(generated_at),
            "totals": {
                "statement": statement_total,
                "used": used_total,
                "queryable": queryable_total,
            },
            "statement": {
                "total": statement_total,
                "rows": rows,
            },
            "inputs": {
                "queryable_total": queryable_total,
                "used_total": used_total,
                "used_receipt_ids": sorted(used_ids),
                "queryable": receipts,
                "used": used_receipts,
            },
            "attempts": await self.posting_attempts(),
            "checks": checks,
        }

    async def write_artifact(
        self, path: Any, *, generated_at: Optional[Any] = None
    ) -> dict[str, Any]:
        snapshot = await self.snapshot(generated_at=generated_at)
        Path(path).write_text(
            json.dumps(snapshot, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        return snapshot

    async def verify_artifact(self, path: Any) -> dict[str, Any]:
        """Reopen and compare an artifact against the live committed rows."""

        artifact = json.loads(Path(path).read_text(encoding="utf-8"))
        if artifact.get("schema") != ARTIFACT_SCHEMA:
            raise ArtifactMismatch(
                f"unexpected artifact schema {artifact.get('schema')!r}"
            )

        live = await self.snapshot(generated_at=artifact.get("generated_at"))
        expected = dict(artifact)
        expected.pop("generated_at", None)
        actual = dict(live)
        actual.pop("generated_at", None)
        if expected != actual:
            raise ArtifactMismatch("artifact does not match the live database")

        failed = [name for name, ok in live["checks"].items() if not ok]
        if failed:
            raise ArtifactMismatch(
                "artifact reconciliation failed: " + ", ".join(sorted(failed))
            )
        return {
            "ok": True,
            "confirmed_total": live["statement"]["total"],
            "used_input_total": live["inputs"]["used_total"],
            "queryable_input_total": live["inputs"]["queryable_total"],
            "checks": live["checks"],
        }
