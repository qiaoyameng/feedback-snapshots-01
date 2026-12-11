import asyncio
import functools
import typing

import pytest

from databases import Database, ReportStore, STATUS_CONFIRMED, STATUS_PENDING


def async_adapter(wrapped_func):
    @functools.wraps(wrapped_func)
    def run_sync(*args, **kwargs):
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(wrapped_func(*args, **kwargs))
        finally:
            loop.close()

    return run_sync


@pytest.fixture
def database_url(tmp_path):
    return f"sqlite+aiosqlite:///{tmp_path}/report.db"


async def inbox_rows(store: ReportStore):
    return {
        (row["channel"], row["entry_id"]): row
        for row in await store.fetch_inbox()
    }


@async_adapter
async def test_two_channels_keep_their_own_entry_17(database_url):
    """
    Each reporting channel uses its own database connection. The same entry
    id coming from both channels must be stored as two distinct rows.
    """
    db_a = Database(database_url)
    db_b = Database(database_url)
    store = ReportStore(Database(database_url))
    async with db_a, db_b, store._database:
        await store.setup()

        await store.receive("A", 17, 4, database=db_a)
        await store.receive("B", 17, 6, database=db_b)

        rows = await inbox_rows(store)
        assert set(rows) == {("A", 17), ("B", 17)}
        assert rows[("A", 17)]["quantity"] == 4
        assert rows[("B", 17)]["quantity"] == 6
        assert all(row["status"] == STATUS_PENDING for row in rows.values())


@async_adapter
async def test_pending_intake_survives_outer_rollback_but_never_counts(database_url):
    """
    A's intake is durably committed on the channel connection before the
    surrounding business transaction aborts, so the pending row survives the
    rollback while release totals ignore it.
    """
    db_a = Database(database_url)
    db_b = Database(database_url)
    store = ReportStore(Database(database_url))
    async with db_a, db_b, store._database:
        await store.setup()
        await store._database.execute(
            "CREATE TABLE biz_ledger (id INTEGER PRIMARY KEY, note TEXT)"
        )

        await store.receive("A", 17, 4, database=db_a)

        # The outer business transaction on channel A is subsequently undone.
        with pytest.raises(RuntimeError):
            async with db_a.transaction():
                await db_a.execute(
                    "INSERT INTO biz_ledger (id, note) VALUES (1, 'work')"
                )
                raise RuntimeError("outer transaction aborted")

        ledger = await store._database.fetch_val(
            "SELECT COUNT(*) FROM biz_ledger"
        )
        assert ledger == 0

        # A's pending write is still there...
        rows = await inbox_rows(store)
        assert rows[("A", 17)]["status"] == STATUS_PENDING
        assert rows[("A", 17)]["quantity"] == 4

        # ...but B has committed and confirmed its own intake.
        await store.receive("B", 17, 6, database=db_b)
        await store.confirm("B", 17, database=db_b)

        preview = await store.preview()
        preview_items = await preview.items()
        assert {(item["channel"], item["entry_id"]) for item in preview_items} == {
            ("A", 17),
            ("B", 17),
        }
        assert await preview.total() == 6

        release = await store.publish()
        assert release.is_release
        assert release.version == 1
        release_items = await release.items()
        assert {(item["channel"], item["entry_id"]) for item in release_items} == {
            ("B", 17)
        }
        assert await release.total() == 6


@async_adapter
async def test_resubmission_creates_new_release_but_old_revision_is_frozen(
    database_url,
):
    """
    Once v1 is published with B's 6, A resubmitting the actual quantity 5 and
    getting confirmed produces v2 totaling 11. The already published v1 keeps
    reporting 6 and still distinguishes the two channel-17 rows.
    """
    db_a = Database(database_url)
    db_b = Database(database_url)
    store = ReportStore(Database(database_url))
    async with db_a, db_b, store._database:
        await store.setup()

        await store.receive("B", 17, 6, database=db_b)
        await store.confirm("B", 17, database=db_b)
        v1 = await store.publish()
        assert await v1.total() == 6

        # A resubmits with the actual measured quantity.
        await store.receive("A", 17, 4, database=db_a)
        await store.receive("A", 17, 5, database=db_a)
        await store.confirm("A", 17, 5, database=db_a)

        rows = await inbox_rows(store)
        assert rows[("A", 17)]["quantity"] == 5
        assert rows[("A", 17)]["status"] == STATUS_CONFIRMED

        v2 = await store.publish()
        assert v2.version == 2
        assert await v2.total() == 11
        v2_items = {
            (item["channel"], item["entry_id"]): item
            for item in await v2.items()
        }
        assert set(v2_items) == {("A", 17), ("B", 17)}
        assert v2_items[("A", 17)]["quantity"] == 5
        assert v2_items[("B", 17)]["quantity"] == 6

        # The previously published revision is immutable.
        assert await v1.total() == 6
        v1_items = await v1.items()
        assert {(item["channel"], item["entry_id"]) for item in v1_items} == {
            ("B", 17)
        }


@async_adapter
async def test_redelivery_between_persistence_and_ack_counts_once(database_url):
    """
    An interruption lands after B's row is durable but before the
    confirmation receipt returns. After reopening, redelivery is idempotent
    and B still contributes exactly once.
    """
    db_b = Database(database_url)
    async with db_b:
        store = ReportStore(Database(database_url))
        async with store._database:
            await store.setup()
            await store.receive("B", 17, 6, database=db_b)
            # Simulate the process dying before the ack is processed.

    async with Database(database_url) as reopened_db:
        store = ReportStore(reopened_db)
        await store.setup()
        rows = await inbox_rows(store)
        assert rows[("B", 17)]["status"] == STATUS_PENDING

        # The channel redelivers the same intake after reopening.
        await store.receive("B", 17, 6)
        rows = await inbox_rows(store)
        assert len(rows) == 1
        assert rows[("B", 17)]["quantity"] == 6

        await store.confirm("B", 17)
        release = await store.publish()
        assert await release.total() == 6
        assert len(await release.items()) == 1

    # A further reopen must not double count B either.
    async with Database(database_url) as reopened_db:
        store = ReportStore(reopened_db)
        await store.setup()
        assert len(await inbox_rows(store)) == 1
        fetched = await store.get_revision(release.id)
        assert await fetched.total() == 6


@async_adapter
async def test_redelivery_after_confirmation_does_not_overwrite(database_url):
    async with Database(database_url) as db:
        store = ReportStore(db)
        await store.setup()
        await store.receive("B", 17, 6)
        await store.confirm("B", 17, 6)

        # A stale redelivery carrying a wrong number must not touch the row.
        await store.receive("B", 17, 99)
        row = (await inbox_rows(store))[("B", 17)]
        assert row["quantity"] == 6
        assert row["status"] == STATUS_CONFIRMED


@async_adapter
async def test_reopen_restores_preview_and_both_releases(database_url):
    """
    Before and after A is completed, every revision (one preview, two
    releases) must be reopenable from durable storage with identical content.
    """
    async with Database(database_url) as db:
        store = ReportStore(db)
        await store.setup()

        await store.receive("A", 17, 4)
        await store.receive("B", 17, 6)
        await store.confirm("B", 17)

        preview_before = await store.preview()
        release_before = await store.publish()
        assert await preview_before.total() == 6
        assert await release_before.total() == 6
        revision_ids = [preview_before.id, release_before.id]

    async with Database(database_url) as db:
        store = ReportStore(db)
        await store.setup()

        reopened_preview = await store.get_revision(revision_ids[0])
        reopened_release = await store.get_revision(revision_ids[1])
        assert await reopened_preview.total() == 6
        assert len(await reopened_preview.items()) == 2
        assert await reopened_release.total() == 6
        assert len(await reopened_release.items()) == 1

        # Version numbering continues across the reopen.
        await store.confirm("A", 17, 5)
        release_after = await store.publish()
        assert release_after.version == 2
        assert await release_after.total() == 11

        revisions = await store.list_revisions()
        assert [revision.id for revision in revisions] == revision_ids + [
            release_after.id
        ]
        assert [revision.kind for revision in revisions] == [
            "preview",
            "release",
            "release",
        ]

    async with Database(database_url) as db:
        store = ReportStore(db)
        await store.setup()
        for revision_id, expected_total in zip(revision_ids, (6, 6)):
            revision = await store.get_revision(revision_id)
            assert await revision.total() == expected_total
        assert await (await store.get_revision(release_after.id)).total() == 11


@async_adapter
async def test_reader_streaming_old_revision_never_sees_newer_data(database_url):
    """
    A read that is still streaming v1 must not pick up any rows from the v2
    snapshot that gets materialized concurrently, because every revision
    reads its own snapshot table.
    """
    async with Database(database_url) as db:
        store = ReportStore(db)
        await store.setup()
        # WAL lets the v2 writer make progress while a v1 reader is paused
        # mid-stream on another connection.
        await db.execute("PRAGMA journal_mode=WAL")
        await store.receive("B", 17, 6)
        await store.confirm("B", 17)
        v1 = await store.publish()

        paused = asyncio.Event()
        resume = asyncio.Event()
        collected: typing.List[typing.Mapping] = []

        async def stream_v1():
            first = True
            async for item in v1.iterate():
                collected.append(item)
                if first:
                    first = False
                    paused.set()
                    await resume.wait()

        reader = asyncio.create_task(stream_v1())
        await paused.wait()

        # While v1 is half streamed, publish a materially different v2.
        await store.receive("A", 17, 5)
        await store.confirm("A", 17, 5)
        v2 = await store.publish()
        assert await v2.total() == 11

        resume.set()
        await reader

        assert len(collected) == 1
        assert (collected[0]["channel"], collected[0]["entry_id"]) == ("B", 17)
        assert collected[0]["quantity"] == 6

        # A fresh read of v2 sees the complete new snapshot instead.
        assert len(await v2.items()) == 2
        assert await v2.total() == 11
