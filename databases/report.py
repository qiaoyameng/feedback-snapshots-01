import asyncio
import typing
import uuid
from datetime import datetime, timezone

from databases.core import Database

# Inbox rows are only ever counted once they are confirmed.
STATUS_PENDING = "pending"
STATUS_CONFIRMED = "confirmed"

KIND_PREVIEW = "preview"
KIND_RELEASE = "release"


class ReportRevision:
    """
    An immutable, readable snapshot of the report inbox.

    Preview revisions contain every inbox row (pending or confirmed) and only
    sum the confirmed ones. Release revisions contain confirmed rows only.

    Each revision owns its own snapshot table, so a reader that is still
    streaming a revision can never observe rows belonging to a newer revision.
    """

    def __init__(
        self,
        store: "ReportStore",
        revision_id: str,
        kind: str,
        version: typing.Optional[int],
        snapshot_table: str,
    ) -> None:
        self._store = store
        self.id = revision_id
        self.kind = kind
        self.version = version
        self._snapshot_table = snapshot_table

    @property
    def is_release(self) -> bool:
        return self.kind == KIND_RELEASE

    async def items(self) -> typing.List[typing.Mapping[str, typing.Any]]:
        return await self._store._fetch_items(self._snapshot_table)

    async def total(self) -> int:
        return await self._store._fetch_total(self._snapshot_table)

    async def iterate(
        self,
    ) -> typing.AsyncGenerator[typing.Mapping[str, typing.Any], None]:
        async for record in self._store._iterate(self._snapshot_table):
            yield record

    def __repr__(self) -> str:
        label = self.kind if self.version is None else f"{self.kind} v{self.version}"
        return f"ReportRevision(id={self.id!r}, kind={label!r})"


class ReportStore:
    """
    Versioned report store built on top of a :class:`Database`.

    Intake from every reporting channel lands in a durable inbox keyed by
    ``(channel, entry_id)``. Rows stay ``pending`` until explicitly confirmed
    and are therefore invisible to release totals even when the business
    transaction that surrounded the intake is rolled back.

    Preview and release operations materialize immutable snapshot tables, so
    published revisions keep returning the same numbers while newer revisions
    are produced alongside them.
    """

    def __init__(self, database: Database) -> None:
        self._database = database
        self._revision_lock = asyncio.Lock()
        self._next_version = 1

    async def setup(self) -> None:
        await self._database.execute(
            (
                "CREATE TABLE IF NOT EXISTS report_inbox ("
                "channel TEXT NOT NULL, "
                "entry_id INTEGER NOT NULL, "
                "quantity INTEGER NOT NULL, "
                "status TEXT NOT NULL, "
                "updated_at TEXT NOT NULL, "
                "PRIMARY KEY (channel, entry_id)"
                ")"
            )
        )
        await self._database.execute(
            (
                "CREATE TABLE IF NOT EXISTS report_revisions ("
                "revision_id TEXT PRIMARY KEY, "
                "kind TEXT NOT NULL, "
                "version INTEGER, "
                "snapshot_table TEXT NOT NULL, "
                "created_at TEXT NOT NULL"
                ")"
            )
        )
        max_version = await self._database.fetch_val(
            "SELECT COALESCE(MAX(version), 0) FROM report_revisions"
        )
        self._next_version = int(max_version) + 1

    async def receive(
        self,
        channel: str,
        entry_id: int,
        quantity: int,
        *,
        database: typing.Optional[Database] = None,
    ) -> None:
        """
        Durably accept an intake row from a reporting channel.

        The row is stored as ``pending`` and committed independently of any
        surrounding business transaction, so it survives an outer rollback
        while remaining excluded from release totals until confirmed.

        Pass the channel's own :class:`Database` connection via ``database``
        when each channel must use its own connection. Redelivery is
        idempotent: the composite primary key collapses duplicates and an
        already confirmed row keeps its confirmed status.
        """
        db = database or self._database
        await db.execute(
            (
                "INSERT INTO report_inbox "
                "(channel, entry_id, quantity, status, updated_at) "
                "VALUES (:channel, :entry_id, :quantity, :status, :updated_at) "
                "ON CONFLICT(channel, entry_id) DO UPDATE SET "
                "quantity = excluded.quantity, "
                "updated_at = excluded.updated_at "
                "WHERE report_inbox.status = :status"
            ),
            {
                "channel": channel,
                "entry_id": entry_id,
                "quantity": quantity,
                "status": STATUS_PENDING,
                "updated_at": self._timestamp(),
            },
        )

    async def confirm(
        self,
        channel: str,
        entry_id: int,
        quantity: typing.Optional[int] = None,
        *,
        database: typing.Optional[Database] = None,
    ) -> None:
        """
        Mark an intake row as confirmed, optionally correcting its quantity
        (for example when a channel resubmits the actual measured amount).
        """
        db = database or self._database
        await db.execute(
            (
                "UPDATE report_inbox "
                "SET status = :status, "
                "quantity = COALESCE(:quantity, quantity), "
                "updated_at = :updated_at "
                "WHERE channel = :channel AND entry_id = :entry_id"
            ),
            {
                "status": STATUS_CONFIRMED,
                "quantity": quantity,
                "updated_at": self._timestamp(),
                "channel": channel,
                "entry_id": entry_id,
            },
        )

    async def fetch_inbox(self) -> typing.List[typing.Mapping[str, typing.Any]]:
        rows = await self._database.fetch_all(
            (
                "SELECT channel, entry_id, quantity, status, updated_at "
                "FROM report_inbox ORDER BY channel, entry_id"
            )
        )
        return [self._row_to_mapping(row) for row in rows]

    async def preview(self) -> ReportRevision:
        """
        Build a preview revision containing every inbox row. Pending rows are
        visible but never contribute to the revision total.
        """
        return await self._create_revision(KIND_PREVIEW)

    async def publish(self) -> ReportRevision:
        """
        Build an immutable release revision containing confirmed rows only.
        """
        return await self._create_revision(KIND_RELEASE)

    async def list_revisions(self) -> typing.List[ReportRevision]:
        rows = await self._database.fetch_all(
            (
                "SELECT revision_id, kind, version, snapshot_table "
                "FROM report_revisions ORDER BY created_at, revision_id"
            )
        )
        return [
            ReportRevision(
                self,
                row["revision_id"],
                row["kind"],
                row["version"],
                row["snapshot_table"],
            )
            for row in rows
        ]

    async def get_revision(self, revision_id: str) -> ReportRevision:
        row = await self._database.fetch_one(
            (
                "SELECT revision_id, kind, version, snapshot_table "
                "FROM report_revisions WHERE revision_id = :revision_id"
            ),
            {"revision_id": revision_id},
        )
        if row is None:
            raise KeyError(revision_id)
        return ReportRevision(
            self,
            row["revision_id"],
            row["kind"],
            row["version"],
            row["snapshot_table"],
        )

    async def _create_revision(self, kind: str) -> ReportRevision:
        async with self._revision_lock:
            revision_id = uuid.uuid4().hex
            # The table name is derived from a generated UUID, never from
            # caller supplied text, so interpolating it is safe.
            snapshot_table = f"report_snapshot_{revision_id}"
            if kind == KIND_RELEASE:
                version: typing.Optional[int] = self._next_version
                self._next_version += 1
                confirmed_filter = " WHERE status = :status"
                filter_values: typing.Optional[typing.Dict[str, str]] = {
                    "status": STATUS_CONFIRMED
                }
            else:
                version = None
                confirmed_filter = ""
                filter_values = None

            async with self._database.transaction():
                await self._database.execute(
                    (
                        f"CREATE TABLE {snapshot_table} ("
                        "channel TEXT NOT NULL, "
                        "entry_id INTEGER NOT NULL, "
                        "quantity INTEGER NOT NULL, "
                        "confirmed INTEGER NOT NULL, "
                        "PRIMARY KEY (channel, entry_id)"
                        ")"
                    )
                )
                insert_values = filter_values.copy() if filter_values else {}
                await self._database.execute(
                    (
                        f"INSERT INTO {snapshot_table} "
                        "(channel, entry_id, quantity, confirmed) "
                        "SELECT channel, entry_id, quantity, "
                        "CASE status WHEN :confirmed THEN 1 ELSE 0 END "
                        f"FROM report_inbox{confirmed_filter}"
                    ),
                    {**insert_values, "confirmed": STATUS_CONFIRMED},
                )
                await self._database.execute(
                    (
                        "INSERT INTO report_revisions "
                        "(revision_id, kind, version, snapshot_table, created_at) "
                        "VALUES (:revision_id, :kind, :version, "
                        ":snapshot_table, :created_at)"
                    ),
                    {
                        "revision_id": revision_id,
                        "kind": kind,
                        "version": version,
                        "snapshot_table": snapshot_table,
                        "created_at": self._timestamp(),
                    },
                )

            return ReportRevision(self, revision_id, kind, version, snapshot_table)

    async def _fetch_items(
        self, snapshot_table: str
    ) -> typing.List[typing.Mapping[str, typing.Any]]:
        rows = await self._database.fetch_all(
            (
                f"SELECT channel, entry_id, quantity, confirmed "
                f"FROM {snapshot_table} ORDER BY channel, entry_id"
            )
        )
        return [self._row_to_mapping(row) for row in rows]

    async def _fetch_total(self, snapshot_table: str) -> int:
        value = await self._database.fetch_val(
            (
                f"SELECT COALESCE(SUM(quantity), 0) FROM {snapshot_table} "
                "WHERE confirmed = 1"
            )
        )
        return int(value)

    async def _iterate(
        self, snapshot_table: str
    ) -> typing.AsyncGenerator[typing.Mapping[str, typing.Any], None]:
        async for row in self._database.iterate(
            (
                f"SELECT channel, entry_id, quantity, confirmed "
                f"FROM {snapshot_table} ORDER BY channel, entry_id"
            )
        ):
            yield self._row_to_mapping(row)

    @staticmethod
    def _row_to_mapping(row: typing.Any) -> typing.Mapping[str, typing.Any]:
        return {key: row[key] for key in row.keys()}

    @staticmethod
    def _timestamp() -> str:
        return datetime.now(timezone.utc).isoformat()
