"""Two-team stock allocation over aiosqlite.

Each team holds its own connection to a shared database file and stages its
review roster in a per-connection TEMP table named ``staging``. TEMP tables
are private to the connection that created them, so one team can never read
or confirm rows from the other team's roster.

The official ledger lives in persistent tables shared by both connections.
Confirmations run inside BEGIN IMMEDIATE transactions so concurrent
submissions are serialized and the confirmed total can never exceed the
ledger total. Confirmations are idempotent per ``request_id``: replaying a
request returns the original receipt without reallocating.
"""

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS ledger (
    item TEXT PRIMARY KEY,
    total INTEGER NOT NULL,
    confirmed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS confirmations (
    request_id TEXT NOT NULL,
    team TEXT NOT NULL,
    item TEXT NOT NULL,
    contact TEXT NOT NULL,
    seq INTEGER NOT NULL,
    PRIMARY KEY (request_id, seq)
);
"""


class StaleAvailabilityError(Exception):
    """The requester's view of the allocatable balance is out of date."""

    def __init__(self, item, requested, available):
        super().__init__(
            f"stale availability for {item!r}: requested {requested}, "
            f"only {available} allocatable now"
        )
        self.item = item
        self.requested = requested
        self.available = available


class RosterShortfallError(Exception):
    """The team's own staging roster does not contain enough entries."""

    def __init__(self, team, requested, present):
        super().__init__(
            f"roster shortfall for team {team!r}: requested {requested}, "
            f"only {present} entries in staging"
        )
        self.team = team
        self.requested = requested
        self.present = present


class Receipt:
    def __init__(self, request_id, team, item, contacts, replayed=False):
        self.request_id = request_id
        self.team = team
        self.item = item
        self.contacts = tuple(contacts)
        self.replayed = replayed

    @property
    def quantity(self):
        return len(self.contacts)

    def __repr__(self):
        return (
            f"Receipt(request_id={self.request_id!r}, team={self.team!r}, "
            f"item={self.item!r}, contacts={self.contacts!r}, "
            f"replayed={self.replayed!r})"
        )


async def init_store(path, item, total):
    """Create the persistent schema and seed the official ledger."""
    async with aiosqlite.connect(str(path)) as db:
        await db.executescript(SCHEMA)
        await db.execute("DELETE FROM confirmations")
        await db.execute("DELETE FROM ledger")
        await db.execute(
            "INSERT INTO ledger (item, total, confirmed) VALUES (?, ?, 0)",
            (item, total),
        )
        await db.commit()


async def correct_ledger(path, item, new_total):
    """Shift-switch correction of the official ledger total."""
    async with aiosqlite.connect(str(path)) as db:
        await db.execute(
            "UPDATE ledger SET total = ? WHERE item = ?", (new_total, item)
        )
        await db.commit()


class TeamSession:
    """One team's connection, with its private ``staging`` roster."""

    def __init__(self, path, team):
        self.path = str(path)
        self.team = team
        self.db = None

    async def open(self, roster):
        self.db = await aiosqlite.connect(self.path, isolation_level=None)
        await self.db.execute("PRAGMA busy_timeout = 5000")
        await self.db.execute(
            "CREATE TEMP TABLE staging (name TEXT PRIMARY KEY)"
        )
        await self.db.executemany(
            "INSERT INTO staging (name) VALUES (?)", [(name,) for name in roster]
        )
        return self

    async def close(self):
        if self.db is not None:
            await self.db.close()
            self.db = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.close()

    async def staging_names(self):
        cursor = await self.db.execute("SELECT name FROM staging ORDER BY name")
        return [row[0] for row in await cursor.fetchall()]

    async def read_available(self, item):
        """Fresh read of the official ledger balance from this connection."""
        cursor = await self.db.execute(
            "SELECT total, confirmed FROM ledger WHERE item = ?", (item,)
        )
        row = await cursor.fetchone()
        if row is None:
            raise KeyError(item)
        return row[0] - row[1]

    async def confirmed_contacts(self, team=None):
        """Read back confirmed receipts from the official ledger tables."""
        if team is None:
            team = self.team
        cursor = await self.db.execute(
            "SELECT contact FROM confirmations WHERE team = ? "
            "ORDER BY request_id, seq",
            (team,),
        )
        return [row[0] for row in await cursor.fetchall()]

    async def confirm(self, request_id, item, quantity):
        """Confirm ``quantity`` units of ``item`` from this team's roster.

        Idempotent per ``request_id``: an already-confirmed request returns
        its original receipt without reallocating. Raises
        :class:`RosterShortfallError` when the team's own staging list lacks
        entries, or :class:`StaleAvailabilityError` when the caller's view of
        the allocatable balance is stale.
        """
        if quantity <= 0:
            raise ValueError("quantity must be positive")
        await self.db.execute("BEGIN IMMEDIATE")
        try:
            cursor = await self.db.execute(
                "SELECT contact FROM confirmations WHERE request_id = ? "
                "ORDER BY seq",
                (request_id,),
            )
            existing = [row[0] for row in await cursor.fetchall()]
            if existing:
                await self.db.execute("COMMIT")
                return Receipt(request_id, self.team, item, existing, replayed=True)

            cursor = await self.db.execute("SELECT COUNT(*) FROM staging")
            (present,) = await cursor.fetchone()
            if quantity > present:
                raise RosterShortfallError(self.team, quantity, present)

            cursor = await self.db.execute(
                "SELECT total, confirmed FROM ledger WHERE item = ?", (item,)
            )
            row = await cursor.fetchone()
            if row is None:
                raise KeyError(item)
            available = row[0] - row[1]
            if quantity > available:
                raise StaleAvailabilityError(item, quantity, available)

            cursor = await self.db.execute(
                "SELECT name FROM staging ORDER BY name LIMIT ?", (quantity,)
            )
            contacts = [r[0] for r in await cursor.fetchall()]
            await self.db.executemany(
                "INSERT INTO confirmations (request_id, team, item, contact, seq) "
                "VALUES (?, ?, ?, ?, ?)",
                [
                    (request_id, self.team, item, contact, seq)
                    for seq, contact in enumerate(contacts)
                ],
            )
            await self.db.execute(
                "UPDATE ledger SET confirmed = confirmed + ? WHERE item = ?",
                (quantity, item),
            )
            await self.db.execute("COMMIT")
            return Receipt(request_id, self.team, item, contacts)
        except BaseException:
            await self.db.execute("ROLLBACK")
            raise
