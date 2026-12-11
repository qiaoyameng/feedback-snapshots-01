"""
Regression tests for identity based projection lookup on Records.

The reconciliation export projects two columns that are both titled
``quantity`` (the book quantity and the original document count), in either
order.  String based access keeps the historical "last column with that name
wins" behaviour, while access with the query's own projection objects is
resolved per query by object identity.
"""

import asyncio
import pathlib

import pytest
import sqlalchemy as sa
from sqlalchemy import Column, Integer, MetaData, Table, literal, select
from sqlalchemy.dialects import sqlite

from databases import Database
from databases.backends.common.records import create_column_maps


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def sqlite_url(tmp_path: pathlib.Path) -> str:
    db_path = tmp_path / "reconciliation.db"
    metadata = MetaData()
    book = Table(
        "recon_book",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("quantity", Integer),
    )
    original = Table(
        "recon_original",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("quantity", Integer),
    )
    history = Table(
        "recon_history",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("quantity", Integer),
    )

    engine = sa.create_engine(f"sqlite:///{db_path}")
    metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(book.insert().values(id=1, quantity=12))
        conn.execute(original.insert().values(id=1, quantity=2))
        conn.execute(
            history.insert(),
            [{"id": i, "quantity": i} for i in range(1, 100_001)],
        )
    engine.dispose()

    return f"sqlite+aiosqlite:///{db_path}"


def _labeled_queries():
    """Two queries with identical display titles, opposite projection order."""
    metadata = MetaData()
    book = Table(
        "recon_book",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("quantity", Integer),
    )
    original = Table(
        "recon_original",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("quantity", Integer),
    )
    # These mirror the tables created by the fixture; the queries only need
    # the column objects and are compiled against the sqlite dialect.
    book_quantity = book.c.quantity.label("quantity")
    original_quantity = original.c.quantity.label("quantity")
    query_a = select(book_quantity, original_quantity)
    query_b = select(original_quantity, book_quantity)
    return (
        query_a,
        query_b,
        book_quantity,
        original_quantity,
        book.c.quantity,
        original.c.quantity,
    )


async def _assert_ordered_rows(
    database,
    query,
    book_label,
    original_label,
    book_column,
    original_column,
    expected,
):
    row = await database.fetch_one(query)
    assert row[0] == expected[0]
    assert row[1] == expected[1]
    # New interface: the exact projection objects of this query.
    assert row[book_label] == 12
    assert row[original_label] == 2
    # The underlying table columns keep resolving through the legacy map.
    assert row[book_column] == 12
    assert row[original_column] == 2
    # Historical string interface: last same-named label wins.
    return row["quantity"]


def test_duplicate_quantity_object_lookup_fetch_all(sqlite_url):
    async def scenario():
        (
            query_a,
            query_b,
            book_label,
            original_label,
            book_column,
            original_column,
        ) = _labeled_queries()

        async with Database(sqlite_url) as database:
            rows_a = await database.fetch_all(query_a)
            rows_b = await database.fetch_all(query_b)
            assert len(rows_a) == len(rows_b) == 1

            string_a = await _assert_ordered_rows(
                database,
                query_a,
                book_label,
                original_label,
                book_column,
                original_column,
                (12, 2),
            )
            string_b = await _assert_ordered_rows(
                database,
                query_b,
                book_label,
                original_label,
                book_column,
                original_column,
                (2, 12),
            )
            # Projection A ends with the original count (2); B ends with the
            # book quantity (12). The string contract is order dependent.
            assert string_a == 2
            assert string_b == 12

            # The two finished result sets stay independently consumable.
            assert rows_a[0][book_label] == 12
            assert rows_a[0][original_label] == 2
            assert rows_b[0][book_label] == 12
            assert rows_b[0][original_label] == 2
            assert list(rows_a[0].keys()) == ["quantity", "quantity"]
            assert list(rows_b[0].keys()) == ["quantity", "quantity"]

    _run(scenario())


def test_foreign_table_column_cannot_resolve(sqlite_url):
    async def scenario():
        query_a, _, book_label, original_label, _, _ = _labeled_queries()
        foreign = Table("other_recon_table", MetaData(), Column("quantity", Integer))

        async with Database(sqlite_url) as database:
            row = await database.fetch_one(query_a)
            with pytest.raises(KeyError):
                row[foreign.c.quantity]
            # The query's own objects still resolve.
            assert row[book_label] == 12
            assert row[original_label] == 2

    _run(scenario())


def test_derived_projections_distinguished_by_actual_objects(sqlite_url):
    async def scenario():
        integer_quantity = literal(12).label("quantity")
        string_quantity = literal("002").label("quantity")
        query = select(integer_quantity, string_quantity)

        async with Database(sqlite_url) as database:
            row = await database.fetch_one(query)

            assert row[0] == 12 and isinstance(row[0], int)
            assert row[1] == "002" and isinstance(row[1], str)
            # String label keeps the historical last-wins behaviour, including
            # the leading zero of the second projection.
            assert row["quantity"] == "002"
            assert isinstance(row["quantity"], str)
            assert list(row.keys()) == ["quantity", "quantity"]

            # The new interface distinguishes the two actual projection objects
            # of this derived query despite the shared display label.
            assert row[integer_quantity] == 12
            assert isinstance(row[integer_quantity], int)
            assert row[string_quantity] == "002"
            assert isinstance(row[string_quantity], str)

            streamed = []
            async for streamed_row in database.iterate(query):
                streamed.append(
                    (
                        streamed_row[integer_quantity],
                        streamed_row[string_quantity],
                        streamed_row[0],
                        streamed_row[1],
                        streamed_row["quantity"],
                    )
                )
            assert streamed == [(12, "002", 12, "002", "002")]

    _run(scenario())


def test_executions_do_not_share_lookup_results(sqlite_url):
    async def scenario():
        (
            query_a,
            query_b,
            book_label,
            original_label,
            _,
            _,
        ) = _labeled_queries()
        derived_int = literal(12).label("quantity")
        derived_str = literal("002").label("quantity")
        query_derived = select(derived_int, derived_str)

        async with Database(sqlite_url) as database:
            # Alternate executions that switch order, types and aliases.
            for _ in range(3):
                row_a = await database.fetch_one(query_a)
                row_b = await database.fetch_one(query_b)
                row_d = await database.fetch_one(query_derived)

                assert row_a[book_label] == 12
                assert row_a[original_label] == 2
                assert row_a["quantity"] == 2

                assert row_b[book_label] == 12
                assert row_b[original_label] == 2
                assert row_b["quantity"] == 12

                assert row_d[derived_int] == 12
                assert row_d[derived_str] == "002"
                assert row_d["quantity"] == "002"

    _run(scenario())


def test_concurrent_streaming_reads_advance_independently(sqlite_url):
    async def consume(database, query, first_object, second_object, tag):
        seen = []
        async for row in database.iterate(query):
            seen.append((row[first_object], row[second_object], row["quantity"]))
        return tag, seen

    async def scenario():
        query_a, query_b, book_label, original_label, _, _ = _labeled_queries()

        async with Database(sqlite_url) as database:
            result_a, result_b = await asyncio.gather(
                consume(database, query_a, book_label, original_label, "A"),
                consume(database, query_b, original_label, book_label, "B"),
            )

        tag_a, rows_a = result_a
        tag_b, rows_b = result_b
        assert tag_a == "A" and rows_a == [(12, 2, 2)]
        assert tag_b == "B" and rows_b == [(2, 12, 12)]

    _run(scenario())


def test_concurrent_large_streams_do_not_buffer_all_rows(sqlite_url):
    async def count_history(database):
        count = 0
        last_quantity = None
        async for row in database.iterate(
            select(
                sa.table(
                    "recon_history",
                    sa.column("id", Integer),
                    sa.column("quantity", Integer),
                )
            )
        ):
            count += 1
            last_quantity = row[1]
        return count, last_quantity

    async def small_stream(database):
        query_a, _, book_label, original_label, _, _ = _labeled_queries()
        values = []
        async for row in database.iterate(query_a):
            values.append((row[book_label], row[original_label]))
        return values

    async def scenario():
        async with Database(sqlite_url) as database:
            (count, last_quantity), small = await asyncio.gather(
                count_history(database),
                small_stream(database),
            )
        assert count == 100_000
        assert last_quantity == 100_000
        assert small == [(12, 2)]

    _run(scenario())


def test_disconnect_and_reopen_rereads_same_query(sqlite_url):
    async def scenario():
        query_a, _, book_label, original_label, _, _ = _labeled_queries()
        database = Database(sqlite_url)
        await database.connect()
        try:
            row = await database.fetch_one(query_a)
            assert row[book_label] == 12
            assert row[original_label] == 2

            await database.disconnect()
            await database.connect()

            # The same compiled query objects remain valid after reopening.
            row = await database.fetch_one(query_a)
            assert row[book_label] == 12
            assert row[original_label] == 2
            assert row["quantity"] == 2
        finally:
            await database.disconnect()

        # A brand new connection against the same file also reads the data.
        async with Database(sqlite_url) as reopened:
            row = await reopened.fetch_one(query_a)
            assert row[book_label] == 12
            assert row[original_label] == 2

    _run(scenario())


def test_create_column_maps_are_per_query_identity_maps():
    metadata = MetaData()
    book = Table(
        "book",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("quantity", Integer),
    )
    original = Table(
        "original",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("quantity", Integer),
    )

    query_a = select(book.c.quantity, original.c.quantity)
    query_b = select(original.c.quantity, book.c.quantity)

    maps_a = create_column_maps(
        query_a.compile(dialect=sqlite.dialect())._result_columns
    )
    maps_b = create_column_maps(
        query_b.compile(dialect=sqlite.dialect())._result_columns
    )

    objects_a = maps_a[3]
    objects_b = maps_b[3]
    assert objects_a[id(book.c.quantity)][0] == 0
    assert objects_a[id(original.c.quantity)][0] == 1
    assert objects_b[id(original.c.quantity)][0] == 0
    assert objects_b[id(book.c.quantity)][0] == 1
    # The maps are distinct objects and never share lookup state.
    assert maps_a is not maps_b
    assert objects_a is not objects_b
