"""
Receivables close-of-shift service.

The service publishes the official close-of-shift status and the official
balance of every order for a business shift. A shift has two independent
routes, each carrying its own sequence space and coverage receipts:

- the order route, carrying order originals, and
- the payment route, carrying payment originals and reversal originals.

A shift only reaches an official, published close once *both* routes have a
coverage receipt whose sequence covers every original recorded on that route.
Publishing appends a new immutable report version; versions are never updated
or removed, so historical queries always return the version that was visible
at the time.

Balances are recomputed from the covered originals every time a version is
published: ``balance = order amount - covered payments + covered reversals``.
Reversals therefore always reduce the netted payment amount instead of being
counted as another charge, and an order/payment/reversal is applied at most
once because each original has a unique identifier and a single row.

All state lives in SQLite and every state change is wrapped in an explicit
transaction, so a crash between durable input and report publication leaves a
consistent store that simply republishes on the next coverage receipt without
duplicating originals or versions.
"""

import asyncio
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import aiosqlite

ORDER_ROUTE = "order"
PAYMENT_ROUTE = "payment"
_ROUTES = (ORDER_ROUTE, PAYMENT_ROUTE)

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS orders (
        order_id   TEXT PRIMARY KEY,
        shift_id   TEXT NOT NULL,
        amount     INTEGER NOT NULL,
        route_seq  INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS payments (
        payment_id TEXT PRIMARY KEY,
        order_id   TEXT NOT NULL,
        shift_id   TEXT NOT NULL,
        amount     INTEGER NOT NULL,
        route_seq  INTEGER NOT NULL,
        FOREIGN KEY (order_id) REFERENCES orders (order_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS reversals (
        reversal_id TEXT PRIMARY KEY,
        payment_id  TEXT NOT NULL,
        shift_id    TEXT NOT NULL,
        amount      INTEGER NOT NULL,
        route_seq   INTEGER NOT NULL,
        FOREIGN KEY (payment_id) REFERENCES payments (payment_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS coverage_receipts (
        receipt_id  TEXT PRIMARY KEY,
        shift_id    TEXT NOT NULL,
        route       TEXT NOT NULL,
        through_seq INTEGER NOT NULL,
        recorded_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS shift_reports (
        shift_id         TEXT NOT NULL,
        version          INTEGER NOT NULL,
        balance          INTEGER NOT NULL,
        order_route_seq  INTEGER NOT NULL,
        payment_route_seq INTEGER NOT NULL,
        published_at     TEXT NOT NULL,
        PRIMARY KEY (shift_id, version)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS report_entries (
        shift_id        TEXT NOT NULL,
        version         INTEGER NOT NULL,
        order_id        TEXT NOT NULL,
        original_amount INTEGER NOT NULL,
        payment_amount  INTEGER NOT NULL,
        reversal_amount INTEGER NOT NULL,
        balance         INTEGER NOT NULL,
        PRIMARY KEY (shift_id, version, order_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS report_deliveries (
        shift_id     TEXT NOT NULL,
        version      INTEGER NOT NULL,
        customer_id  TEXT NOT NULL,
        delivered_at TEXT NOT NULL,
        PRIMARY KEY (shift_id, version, customer_id)
    )
    """,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class OrderEntry:
    """One order's covered amounts and official balance inside a report."""

    order_id: str
    original_amount: int
    payment_amount: int
    reversal_amount: int
    balance: int


@dataclass(frozen=True)
class Report:
    """An immutable, officially published close-of-shift report version."""

    shift_id: str
    version: int
    balance: int
    order_route_seq: int
    payment_route_seq: int
    published_at: str
    entries: Tuple[OrderEntry, ...]


@dataclass(frozen=True)
class VersionInfo:
    """Archive row describing one published version of a shift."""

    version: int
    balance: int
    published_at: str


@dataclass(frozen=True)
class ReceiptInfo:
    """A recorded coverage receipt for one route of a shift."""

    receipt_id: str
    route: str
    through_seq: int
    recorded_at: str


@dataclass(frozen=True)
class RouteCoverage:
    """Coverage state of a single route: frontier versus required sequence."""

    frontier: int
    required: int
    has_receipt: bool

    @property
    def complete(self) -> bool:
        return self.has_receipt and self.frontier >= self.required


@dataclass(frozen=True)
class ShiftStatus:
    """Close-of-shift status including coverage evidence and versions."""

    shift_id: str
    closed: bool
    current_version: Optional[int]
    current_balance: Optional[int]
    order_route: RouteCoverage
    payment_route: RouteCoverage
    receipts: Tuple[ReceiptInfo, ...]
    versions: Tuple[VersionInfo, ...]


class ReceivablesService:
    """Async receivables service backed by a single SQLite database."""

    def __init__(self, database: str, db: aiosqlite.Connection) -> None:
        self._database = database
        self._db = db
        # One connection means one transaction state at a time; a single lock
        # serializes every access so writes never interleave and readers never
        # observe uncommitted rows.
        self._lock = asyncio.Lock()

    @classmethod
    async def open(cls, database: Any) -> "ReceivablesService":
        """Open (creating if needed) the service database."""
        path = str(Path(database))
        db = await aiosqlite.connect(path, isolation_level=None)
        db.row_factory = aiosqlite.Row
        service = cls(path, db)
        await service._initialize()
        return service

    async def close(self) -> None:
        await self._db.close()

    async def __aenter__(self) -> "ReceivablesService":
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await self.close()

    async def _initialize(self) -> None:
        for statement in _SCHEMA:
            await self._db.execute(statement)

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[None]:
        await self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:  # noqa: B036
            await self._db.rollback()
            raise
        else:
            await self._db.commit()

    @staticmethod
    def _check_amount(amount: int, route_seq: int) -> None:
        if not isinstance(amount, int) or amount <= 0:
            raise ValueError("amount must be a positive integer")
        if not isinstance(route_seq, int) or route_seq <= 0:
            raise ValueError("route sequence must be a positive integer")

    async def record_order(
        self, order_id: str, shift_id: str, amount: int, route_seq: int
    ) -> bool:
        """Record an order original on the order route.

        Returns ``True`` when the order was new and ``False`` when the same
        original was already recorded. A conflicting re-delivery raises
        ``ValueError`` instead of silently changing the original.
        """
        self._check_amount(amount, route_seq)
        async with self._lock, self._transaction():
            cursor = await self._db.execute(
                "INSERT OR IGNORE INTO orders "
                "(order_id, shift_id, amount, route_seq) VALUES (?, ?, ?, ?)",
                (order_id, shift_id, amount, route_seq),
            )
            created = cursor.rowcount > 0
            if not created:
                rows = await self._db.execute_fetchall(
                    "SELECT shift_id, amount, route_seq FROM orders "
                    "WHERE order_id = ?",
                    (order_id,),
                )
                existing = rows[0]
                if (
                    existing["shift_id"] != shift_id
                    or existing["amount"] != amount
                    or existing["route_seq"] != route_seq
                ):
                    raise ValueError(
                        f"conflicting original already recorded: {order_id}"
                    )
            await self._publish_if_covered(shift_id)
            return created

    async def record_payment(
        self, payment_id: str, order_id: str, amount: int, route_seq: int
    ) -> bool:
        """Record a payment original explicitly pointing at an order."""
        self._check_amount(amount, route_seq)
        async with self._lock, self._transaction():
            orders = await self._db.execute_fetchall(
                "SELECT shift_id FROM orders WHERE order_id = ?", (order_id,)
            )
            if not orders:
                raise ValueError(
                    f"unknown order for payment {payment_id}: {order_id}"
                )
            shift_id = orders[0]["shift_id"]
            cursor = await self._db.execute(
                "INSERT OR IGNORE INTO payments "
                "(payment_id, order_id, shift_id, amount, route_seq) "
                "VALUES (?, ?, ?, ?, ?)",
                (payment_id, order_id, shift_id, amount, route_seq),
            )
            created = cursor.rowcount > 0
            if not created:
                rows = await self._db.execute_fetchall(
                    "SELECT order_id, amount, route_seq FROM payments "
                    "WHERE payment_id = ?",
                    (payment_id,),
                )
                existing = rows[0]
                if (
                    existing["order_id"] != order_id
                    or existing["amount"] != amount
                    or existing["route_seq"] != route_seq
                ):
                    raise ValueError(
                        f"conflicting original already recorded: {payment_id}"
                    )
            await self._publish_if_covered(shift_id)
            return created

    async def record_reversal(
        self, reversal_id: str, payment_id: str, amount: int, route_seq: int
    ) -> bool:
        """Record a reversal original explicitly pointing at a payment."""
        self._check_amount(amount, route_seq)
        async with self._lock, self._transaction():
            payments = await self._db.execute_fetchall(
                "SELECT shift_id, amount FROM payments WHERE payment_id = ?",
                (payment_id,),
            )
            if not payments:
                raise ValueError(
                    f"unknown payment for reversal {reversal_id}: {payment_id}"
                )
            if amount > payments[0]["amount"]:
                raise ValueError(
                    f"reversal {reversal_id} exceeds payment {payment_id}"
                )
            shift_id = payments[0]["shift_id"]
            cursor = await self._db.execute(
                "INSERT OR IGNORE INTO reversals "
                "(reversal_id, payment_id, shift_id, amount, route_seq) "
                "VALUES (?, ?, ?, ?, ?)",
                (reversal_id, payment_id, shift_id, amount, route_seq),
            )
            created = cursor.rowcount > 0
            if not created:
                rows = await self._db.execute_fetchall(
                    "SELECT payment_id, amount, route_seq FROM reversals "
                    "WHERE reversal_id = ?",
                    (reversal_id,),
                )
                existing = rows[0]
                if (
                    existing["payment_id"] != payment_id
                    or existing["amount"] != amount
                    or existing["route_seq"] != route_seq
                ):
                    raise ValueError(
                        f"conflicting original already recorded: {reversal_id}"
                    )
            await self._publish_if_covered(shift_id)
            return created

    async def record_coverage_receipt(
        self,
        shift_id: str,
        route: str,
        through_seq: int,
        receipt_id: Optional[str] = None,
    ) -> Optional[Report]:
        """Record a route coverage receipt and publish when both routes close.

        Returns the newly published report when this receipt completes the
        shift, otherwise ``None``. Re-delivering a known receipt is idempotent
        and never creates an additional version.
        """
        if route not in _ROUTES:
            raise ValueError(f"unknown route: {route}")
        if not isinstance(through_seq, int) or through_seq <= 0:
            raise ValueError("coverage sequence must be a positive integer")
        if receipt_id is None:
            receipt_id = f"{shift_id}:{route}:{through_seq}"
        async with self._lock, self._transaction():
            await self._db.execute(
                "INSERT OR IGNORE INTO coverage_receipts "
                "(receipt_id, shift_id, route, through_seq, recorded_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (receipt_id, shift_id, route, through_seq, _now()),
            )
            return await self._publish_if_covered(shift_id)

    async def _route_frontiers(self, shift_id: str) -> Dict[str, int]:
        rows = await self._db.execute_fetchall(
            "SELECT route, MAX(through_seq) AS frontier "
            "FROM coverage_receipts WHERE shift_id = ? GROUP BY route",
            (shift_id,),
        )
        return {row["route"]: row["frontier"] for row in rows}

    async def _required_seqs(self, shift_id: str) -> Dict[str, int]:
        order_rows = await self._db.execute_fetchall(
            "SELECT COALESCE(MAX(route_seq), 0) AS seq FROM orders "
            "WHERE shift_id = ?",
            (shift_id,),
        )
        payment_rows = await self._db.execute_fetchall(
            "SELECT COALESCE(MAX(route_seq), 0) AS seq FROM ( "
            "SELECT route_seq FROM payments WHERE shift_id = ? "
            "UNION ALL "
            "SELECT route_seq FROM reversals WHERE shift_id = ?)",
            (shift_id, shift_id),
        )
        return {
            ORDER_ROUTE: order_rows[0]["seq"],
            PAYMENT_ROUTE: payment_rows[0]["seq"],
        }

    async def _publish_if_covered(self, shift_id: str) -> Optional[Report]:
        frontiers = await self._route_frontiers(shift_id)
        if not all(route in frontiers for route in _ROUTES):
            return None
        required = await self._required_seqs(shift_id)
        if any(frontiers[route] < required[route] for route in _ROUTES):
            return None
        # A shift without order originals carries no balances and never
        # produces a report, even if coverage receipts arrive ahead of them.
        if required[ORDER_ROUTE] == 0:
            return None

        order_frontier = frontiers[ORDER_ROUTE]
        payment_frontier = frontiers[PAYMENT_ROUTE]
        entry_rows = await self._db.execute_fetchall(
            "SELECT o.order_id AS order_id, o.amount AS original_amount, "
            "COALESCE((SELECT SUM(p.amount) FROM payments p "
            "  WHERE p.order_id = o.order_id AND p.route_seq <= ?), 0) "
            "AS payment_amount, "
            "COALESCE((SELECT SUM(r.amount) FROM reversals r "
            "  JOIN payments rp ON rp.payment_id = r.payment_id "
            "  WHERE rp.order_id = o.order_id AND r.route_seq <= ?), 0) "
            "AS reversal_amount "
            "FROM orders o WHERE o.shift_id = ? AND o.route_seq <= ? "
            "ORDER BY o.order_id",
            (payment_frontier, payment_frontier, shift_id, order_frontier),
        )
        entries = tuple(
            OrderEntry(
                order_id=row["order_id"],
                original_amount=row["original_amount"],
                payment_amount=row["payment_amount"],
                reversal_amount=row["reversal_amount"],
                balance=(
                    row["original_amount"]
                    - row["payment_amount"]
                    + row["reversal_amount"]
                ),
            )
            for row in entry_rows
        )
        balance = sum(entry.balance for entry in entries)

        # Originals are append-only, so coverage beyond the last covered
        # original only matters when it actually changes the report content.
        latest_rows = await self._db.execute_fetchall(
            "SELECT version, balance FROM shift_reports "
            "WHERE shift_id = ? ORDER BY version DESC LIMIT 1",
            (shift_id,),
        )
        if latest_rows:
            latest = latest_rows[0]
            latest_entries = await self._db.execute_fetchall(
                "SELECT order_id, original_amount, payment_amount, "
                "reversal_amount, balance FROM report_entries "
                "WHERE shift_id = ? AND version = ? ORDER BY order_id",
                (shift_id, latest["version"]),
            )
            latest_content = tuple(tuple(row) for row in latest_entries)
            current_content = tuple(
                (
                    entry.order_id,
                    entry.original_amount,
                    entry.payment_amount,
                    entry.reversal_amount,
                    entry.balance,
                )
                for entry in entries
            )
            if latest["balance"] == balance and latest_content == current_content:
                return None

        version = latest_rows[0]["version"] + 1 if latest_rows else 1
        published_at = _now()
        await self._db.execute(
            "INSERT INTO shift_reports "
            "(shift_id, version, balance, order_route_seq, "
            "payment_route_seq, published_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                shift_id,
                version,
                balance,
                order_frontier,
                payment_frontier,
                published_at,
            ),
        )
        await self._db.executemany(
            "INSERT INTO report_entries "
            "(shift_id, version, order_id, original_amount, payment_amount, "
            "reversal_amount, balance) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    shift_id,
                    version,
                    entry.order_id,
                    entry.original_amount,
                    entry.payment_amount,
                    entry.reversal_amount,
                    entry.balance,
                )
                for entry in entries
            ],
        )
        return Report(
            shift_id=shift_id,
            version=version,
            balance=balance,
            order_route_seq=order_frontier,
            payment_route_seq=payment_frontier,
            published_at=published_at,
            entries=entries,
        )

    async def get_report(
        self, shift_id: str, version: Optional[int] = None
    ) -> Report:
        """Return one published report, or the current version by default."""
        async with self._lock:
            return await self._get_report(shift_id, version)

    async def _get_report(
        self, shift_id: str, version: Optional[int] = None
    ) -> Report:
        if version is None:
            report_rows = await self._db.execute_fetchall(
                "SELECT * FROM shift_reports WHERE shift_id = ? "
                "ORDER BY version DESC LIMIT 1",
                (shift_id,),
            )
        else:
            report_rows = await self._db.execute_fetchall(
                "SELECT * FROM shift_reports WHERE shift_id = ? AND version = ?",
                (shift_id, version),
            )
        if not report_rows:
            raise KeyError(f"no published report for shift {shift_id}")
        report_row = report_rows[0]
        entry_rows = await self._db.execute_fetchall(
            "SELECT * FROM report_entries WHERE shift_id = ? AND version = ? "
            "ORDER BY order_id",
            (shift_id, report_row["version"]),
        )
        entries = tuple(
            OrderEntry(
                order_id=row["order_id"],
                original_amount=row["original_amount"],
                payment_amount=row["payment_amount"],
                reversal_amount=row["reversal_amount"],
                balance=row["balance"],
            )
            for row in entry_rows
        )
        return Report(
            shift_id=shift_id,
            version=report_row["version"],
            balance=report_row["balance"],
            order_route_seq=report_row["order_route_seq"],
            payment_route_seq=report_row["payment_route_seq"],
            published_at=report_row["published_at"],
            entries=entries,
        )

    async def list_versions(self, shift_id: str) -> Tuple[VersionInfo, ...]:
        """Return the full version archive of a shift, oldest first."""
        async with self._lock:
            return await self._list_versions(shift_id)

    async def _list_versions(self, shift_id: str) -> Tuple[VersionInfo, ...]:
        rows = await self._db.execute_fetchall(
            "SELECT version, balance, published_at FROM shift_reports "
            "WHERE shift_id = ? ORDER BY version",
            (shift_id,),
        )
        return tuple(
            VersionInfo(
                version=row["version"],
                balance=row["balance"],
                published_at=row["published_at"],
            )
            for row in rows
        )

    async def shift_status(self, shift_id: str) -> ShiftStatus:
        """Return current close-of-shift status with coverage evidence."""
        async with self._lock:
            frontiers = await self._route_frontiers(shift_id)
            required = await self._required_seqs(shift_id)
            receipt_rows = await self._db.execute_fetchall(
                "SELECT receipt_id, route, through_seq, recorded_at "
                "FROM coverage_receipts WHERE shift_id = ? "
                "ORDER BY route, through_seq",
                (shift_id,),
            )
            receipts = tuple(
                ReceiptInfo(
                    receipt_id=row["receipt_id"],
                    route=row["route"],
                    through_seq=row["through_seq"],
                    recorded_at=row["recorded_at"],
                )
                for row in receipt_rows
            )
            versions = await self._list_versions(shift_id)
            order_route = RouteCoverage(
                frontier=frontiers.get(ORDER_ROUTE, 0),
                required=required[ORDER_ROUTE],
                has_receipt=ORDER_ROUTE in frontiers,
            )
            payment_route = RouteCoverage(
                frontier=frontiers.get(PAYMENT_ROUTE, 0),
                required=required[PAYMENT_ROUTE],
                has_receipt=PAYMENT_ROUTE in frontiers,
            )
            current_version = versions[-1].version if versions else None
            current_balance = versions[-1].balance if versions else None
            return ShiftStatus(
                shift_id=shift_id,
                closed=bool(versions)
                and order_route.complete
                and payment_route.complete,
                current_version=current_version,
                current_balance=current_balance,
                order_route=order_route,
                payment_route=payment_route,
                receipts=receipts,
                versions=versions,
            )

    async def record_delivery(
        self, shift_id: str, version: int, customer_id: str
    ) -> None:
        """Persist that a customer received a published report version."""
        async with self._lock, self._transaction():
            reports = await self._db.execute_fetchall(
                "SELECT 1 FROM shift_reports WHERE shift_id = ? AND version = ?",
                (shift_id, version),
            )
            if not reports:
                raise KeyError(f"unknown report version {version} for shift {shift_id}")
            await self._db.execute(
                "INSERT OR IGNORE INTO report_deliveries "
                "(shift_id, version, customer_id, delivered_at) "
                "VALUES (?, ?, ?, ?)",
                (shift_id, version, customer_id, _now()),
            )

    async def delivery_lookup(self, shift_id: str, customer_id: str) -> Report:
        """Return the report version a customer received, even after restart."""
        async with self._lock:
            rows = await self._db.execute_fetchall(
                "SELECT version FROM report_deliveries "
                "WHERE shift_id = ? AND customer_id = ? "
                "ORDER BY version DESC LIMIT 1",
                (shift_id, customer_id),
            )
            if not rows:
                raise KeyError(
                    f"no delivery for customer {customer_id} on shift {shift_id}"
                )
            return await self._get_report(shift_id, rows[0]["version"])

    async def reversal_target(self, reversal_id: str) -> str:
        """Return the payment a recorded reversal explicitly matches."""
        async with self._lock:
            rows = await self._db.execute_fetchall(
                "SELECT payment_id FROM reversals WHERE reversal_id = ?",
                (reversal_id,),
            )
            if not rows:
                raise KeyError(f"unknown reversal: {reversal_id}")
            return rows[0]["payment_id"]

    async def original_counts(self, shift_id: str) -> Dict[str, int]:
        """Return durable original counts for audit and reconciliation."""
        async with self._lock:
            counts = {}
            for label, table in (
                ("orders", "orders"),
                ("payments", "payments"),
                ("reversals", "reversals"),
            ):
                rows = await self._db.execute_fetchall(
                    f"SELECT COUNT(*) AS total FROM {table} WHERE shift_id = ?",
                    (shift_id,),
                )
                counts[label] = rows[0]["total"]
            return counts

    async def snapshot(self, target: Any) -> None:
        """Write a consistent backup of the service database."""
        async with self._lock:
            async with aiosqlite.connect(str(Path(target))) as backup:
                await self._db.backup(backup)

    async def restore_from(self, source: Any) -> None:
        """Restore a backup in place, simulating crash recovery on restart."""
        if self._database == ":memory:":
            raise ValueError("in-place restore requires a file-backed database")
        async with self._lock:
            await self.close()
            shutil.copyfile(str(Path(source)), self._database)
            self._db = await aiosqlite.connect(self._database, isolation_level=None)
            self._db.row_factory = aiosqlite.Row
            self._lock = asyncio.Lock()
