"""Atomic, transactional re-home of the ``entries`` table.

The engine deliberately uses a raw :mod:`sqlite3` connection (the same DBAPI
connection Alembic hands to a revision) with explicit ``BEGIN`` /
``SAVEPOINT`` / ``COMMIT`` / ``ROLLBACK`` rather than SQLAlchemy batch mode.
Two properties of the stock batch workflow are unsafe for this archive:

1. SQLAlchemy reflection skips expression-based indexes, so a reflected
   "move and copy" silently drops ``ux_entries_lookup``.
2. The batch implementation renames the temporary table to its final name
   *before* rebuilding the indexes.  A failure while creating an index then
   leaves an incomplete table promoted to the official name.

Here every structural change happens inside a single transaction.  SQLite
rolls DDL back, so on any error the original table, indexes and rows are
restored and no temporary table is ever visible as committed data.  Indexes
are recreated only after the swap, and the expression index is built inside a
savepoint that can be retried without abandoning the outer transaction.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from typing import Any

from . import schema

ReaderCheckpoint = Callable[[sqlite3.Connection], None]


class MigrationError(RuntimeError):
    """Raised when a database is not in the expected structural state."""


def connect(path: str) -> sqlite3.Connection:
    """Open a WAL connection under explicit transaction control.

    ``isolation_level=None`` puts pysqlite in autocommit mode so that the
    ``BEGIN`` statements issued below are passed to SQLite verbatim instead
    of being interleaved with the driver's own implicit transactions.
    """
    con = sqlite3.connect(path, timeout=10)
    con.isolation_level = None
    cur = con.cursor()
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA busy_timeout=5000")
    cur.close()
    return con


def _table_columns(con: sqlite3.Connection, table: str) -> tuple[str, ...]:
    return tuple(row[1] for row in con.execute(f'PRAGMA table_info("{table}")'))


def _index_sql(con: sqlite3.Connection, name: str) -> str | None:
    row = con.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND name=?",
        (name,),
    ).fetchone()
    return row[0] if row else None


def detect_variant(con: sqlite3.Connection) -> str:
    """Return ``'a'``/``'b'`` for a legacy table, ``'new'`` for the target."""
    cols = set(_table_columns(con, schema.TABLE))
    if not cols:
        raise MigrationError(f"table {schema.TABLE!r} is missing")
    if "legacy_alias" in cols:
        return "b"
    if "note" in cols:
        return "new"
    if {"id", "code", "status"}.issubset(cols):
        return "a"
    raise MigrationError(f"unrecognised {schema.TABLE!r} columns: {sorted(cols)}")


def get_origin(con: sqlite3.Connection) -> str | None:
    """Read the legacy variant recorded when the upgrade ran."""
    if not con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (schema.ORIGIN_TABLE,),
    ).fetchone():
        return None
    row = con.execute(
        f"SELECT variant FROM {schema.ORIGIN_TABLE} LIMIT 1"
    ).fetchone()
    return row[0] if row else None


def _record_origin(con: sqlite3.Connection, variant: str, index_sql: str) -> None:
    con.execute(f"DROP TABLE IF EXISTS {schema.ORIGIN_TABLE}")
    con.execute(
        f"CREATE TABLE {schema.ORIGIN_TABLE} (variant TEXT NOT NULL, "
        f"original_index_sql TEXT NOT NULL)"
    )
    con.execute(
        f"INSERT INTO {schema.ORIGIN_TABLE}(variant, original_index_sql) "
        f"VALUES(?, ?)",
        (variant, index_sql),
    )


def _record_null_codes(con: sqlite3.Connection) -> None:
    """Persist ids that had a NULL code before the NOT NULL backfill."""
    con.execute(f"DROP TABLE IF EXISTS {schema.NULLCODE_TABLE}")
    con.execute(
        f"CREATE TABLE {schema.NULLCODE_TABLE} (id INTEGER PRIMARY KEY)"
    )
    con.execute(
        f"INSERT INTO {schema.NULLCODE_TABLE}(id) "
        f"SELECT id FROM {schema.TABLE} WHERE code IS NULL"
    )


def _create_expression_index(
    con: sqlite3.Connection, *, fail_once: bool
) -> None:
    """Create the expression index, retrying once after an injected failure."""
    target_sql = schema.EXPRESSION_INDEX_SQL
    if not fail_once:
        con.execute(target_sql)
        return

    for attempt in (1, 2):
        con.execute("SAVEPOINT sp_expr_index")
        try:
            if attempt == 1:
                # Simulate a dependency that could not be created at the
                # expression-index point.  It must not poison the transaction.
                con.execute(
                    "CREATE INDEX _expr_index_probe ON _missing_dependency(_col)"
                )
            con.execute(target_sql)
        except sqlite3.OperationalError:
            con.execute("ROLLBACK TO SAVEPOINT sp_expr_index")
            con.execute("RELEASE SAVEPOINT sp_expr_index")
            if attempt == 2:
                raise
            continue
        else:
            con.execute("RELEASE SAVEPOINT sp_expr_index")
            return


def _rehome(
    con: sqlite3.Connection,
    *,
    create_sql: str,
    copy_select_sql: str,
    fail_index_once: bool = False,
    reader_checkpoint: ReaderCheckpoint | None = None,
    before_swap: Callable[[sqlite3.Connection], None] | None = None,
    within_transaction: Callable[[sqlite3.Connection], None] | None = None,
    progress: Callable[[str, sqlite3.Connection], None] | None = None,
) -> None:
    """Swap ``entries`` for a rebuilt table inside one atomic transaction."""
    con.execute("BEGIN IMMEDIATE")
    try:
        con.execute(f"DROP TABLE IF EXISTS {schema.TEMP_TABLE}")
        con.execute(create_sql)
        con.execute(
            f"INSERT INTO {schema.TEMP_TABLE} {copy_select_sql}"
        )

        if before_swap is not None:
            before_swap(con)

        # Logical-space peak: the old table and its indexes still exist while
        # the fully populated replacement table is present as well.
        if progress is not None:
            progress("copied", con)

        # Index names are database-global, so the old table (and therefore
        # its indexes) must be dropped before the new indexes are built.
        con.execute(f"DROP TABLE {schema.TABLE}")
        con.execute(
            f"ALTER TABLE {schema.TEMP_TABLE} RENAME TO {schema.TABLE}"
        )

        con.execute(schema.PLAIN_INDEX_SQL)
        _create_expression_index(con, fail_once=fail_index_once)
        if progress is not None:
            progress("indexed", con)

        if within_transaction is not None:
            within_transaction(con)

        # Last step before commit: an independent reader must still see the
        # previously committed structure because nothing is visible yet.
        if reader_checkpoint is not None:
            reader_checkpoint(con)

        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise


def upgrade(
    con: sqlite3.Connection,
    *,
    fail_index_once: bool = False,
    reader_checkpoint: ReaderCheckpoint | None = None,
    progress: Callable[[str, sqlite3.Connection], None] | None = None,
) -> str:
    """Upgrade either legacy structure to the target schema.  Returns variant."""
    variant = detect_variant(con)
    if variant == "new":
        raise MigrationError("database is already at the new revision")

    original_index_sql = _index_sql(con, schema.EXPRESSION_INDEX)
    if original_index_sql is None:
        raise MigrationError(
            f"expression index {schema.EXPRESSION_INDEX!r} is missing; "
            f"refusing to migrate without it"
        )

    _rehome(
        con,
        create_sql=schema.NEW_CREATE.replace(
            f"CREATE TABLE {schema.TABLE}",
            f"CREATE TABLE {schema.TEMP_TABLE}",
            1,
        ),
        copy_select_sql=schema.upgrade_select(variant),
        fail_index_once=fail_index_once,
        reader_checkpoint=reader_checkpoint,
        before_swap=_record_null_codes,
        within_transaction=lambda c: _record_origin(c, variant, original_index_sql),
        progress=progress,
    )
    return variant


def downgrade(
    con: sqlite3.Connection,
    *,
    fail_index_once: bool = False,
    reader_checkpoint: ReaderCheckpoint | None = None,
    progress: Callable[[str, sqlite3.Connection], None] | None = None,
) -> str:
    """Reverse the upgrade, restoring the exact legacy variant.  Returns it."""
    variant = get_origin(con)
    if variant is None:
        raise MigrationError(
            "no migration origin recorded; cannot reconstruct a legacy schema"
        )
    if detect_variant(con) != "new":
        raise MigrationError("database is not at the new revision")

    legacy_create = schema.legacy_create(variant).replace(
        f"CREATE TABLE {schema.TABLE}",
        f"CREATE TABLE {schema.TEMP_TABLE}",
        1,
    )
    _rehome(
        con,
        create_sql=legacy_create,
        copy_select_sql=schema.downgrade_select(variant),
        fail_index_once=fail_index_once,
        reader_checkpoint=reader_checkpoint,
        within_transaction=lambda c: (
            c.execute(f"DROP TABLE IF EXISTS {schema.ORIGIN_TABLE}"),
            c.execute(f"DROP TABLE IF EXISTS {schema.NULLCODE_TABLE}"),
        ),
        progress=progress,
    )
    return variant


def physical_bytes(path: str) -> int:
    """Total on-disk footprint of the main database and WAL sidecars."""
    import os

    total = 0
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(path + suffix):
            total += os.path.getsize(path + suffix)
    return total


def logical_bytes(con: sqlite3.Connection) -> int:
    """Bytes accounted for inside the database via ``dbstat``."""
    return con.execute(
        "SELECT COALESCE(sum(pgsize), 0) FROM dbstat"
    ).fetchone()[0]


def query_plan(con: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()):
    return con.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()


def sqlite_path(url: Any) -> str:
    """Resolve a file-based SQLite SQLAlchemy URL to its filesystem path.

    The Alembic revision runs the structural migration over its own raw
    connection rather than the SQLAlchemy-managed one, so it needs the actual
    file path.  In-memory databases are intentionally unsupported.
    """
    database = getattr(url, "database", None)
    if not database or database == ":memory:":
        raise MigrationError(
            "this migration requires a file-based SQLite database, got "
            f"{url!r}"
        )
    return database
