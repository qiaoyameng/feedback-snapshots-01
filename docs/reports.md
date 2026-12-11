# Versioned Reports

`databases.report.ReportStore` adds a versioned report layer on top of a
regular `Database`. It solves the case where several reporting channels
deliver their own data over independent connections, and each delivery must
be tracked separately even when the channels reuse the same entry numbers.

## Channels and the durable inbox

Every accepted delivery lands in a durable inbox table keyed by the
`(channel, entry_id)` pair. Two channels can therefore each own an entry
`17` without either one overwriting the other.

```python
from databases import Database, ReportStore

database = Database("sqlite+aiosqlite:///report.db")
store = ReportStore(database)

async with database:
    await store.setup()

    # Each channel may pass its own Database connection.
    await store.receive("A", 17, 4, database=channel_a_database)
    await store.receive("B", 17, 6, database=channel_b_database)
```

Intake is committed independently of the business transaction that
surrounds it. If that outer transaction is rolled back, the pending delivery
is still on record, but it is not counted anywhere until it is confirmed.

```python
with contextlib.suppress(RuntimeError):
    async with channel_a_database.transaction():
        await store.receive("A", 17, 4, database=channel_a_database)
        raise RuntimeError("outer business transaction aborted")

# A's row is still present as a pending delivery.
```

## Previews and releases

A preview contains every inbox row. Pending rows are visible, but only
confirmed rows contribute to the total. A release contains confirmed rows
only and is assigned the next monotonically increasing version number.

```python
await store.confirm("B", 17)

preview = await store.preview()
await preview.items()  # both A/17 (pending) and B/17 (confirmed)
await preview.total()  # 6

release = await store.publish()
release.version        # 1
await release.total()  # 6
```

When a channel resubmits a delivery with the actual measured quantity,
confirming the correction and publishing again produces a new release. The
previously published revision is immutable and keeps reporting its original
numbers.

```python
await store.receive("A", 17, 5)
await store.confirm("A", 17, 5)

new_release = await store.publish()
await new_release.total()  # 11 (A/17 = 5 plus B/17 = 6)
await release.total()      # still 6
```

## Reopening after an interruption

Every revision is persisted with its own snapshot table and a row in the
revisions table. Reopening the store restores all previews and releases, and
release versioning continues from the highest version already stored.

```python
store = ReportStore(Database(database_url))
await store.setup()  # recovers the next release version

revisions = await store.list_revisions()
release = await store.get_revision(revision_id)
```

Because intake uses an upsert on `(channel, entry_id)`, a redelivery after an
interruption between persistence and the confirmation receipt collapses onto
the existing row. A channel is counted at most once, and an already
confirmed row is never overwritten by a stale redelivery.

## Readers never see another revision's data

Each revision reads only from its own snapshot table. A reader that is still
streaming one revision cannot pick up rows from a revision that is published
concurrently, even if the newer snapshot is materialized mid-stream.

```python
async for item in release.iterate():
    # always rows of this release, never a half-written newer revision
    ...
```
