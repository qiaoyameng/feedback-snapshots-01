"""Build reproducible legacy archives for the migration tests."""

from __future__ import annotations

import sqlite3

from . import engine
from . import schema

# An unrelated table that happens to use the same column name and the same
# single-quoted token inside an index.  The migration must leave it byte-for
# byte untouched.
UNRELATED_TABLE = "code_labels"
UNRELATED_INDEX = "ux_code_labels_expr"
UNRELATED_INDEX_SQL = (
    f"CREATE UNIQUE INDEX {UNRELATED_INDEX} ON {UNRELATED_TABLE} "
    f"('code', lower(code))"
)
UNRELATED_PLAIN = "ix_code_labels_code"


def _create_unrelated(con: sqlite3.Connection) -> None:
    con.execute(
        f"CREATE TABLE {UNRELATED_TABLE} ("
        "id INTEGER PRIMARY KEY, code TEXT)"
    )
    con.execute(
        f"CREATE INDEX {UNRELATED_PLAIN} ON {UNRELATED_TABLE}(code)"
    )
    con.execute(UNRELATED_INDEX_SQL)
    con.executemany(
        f"INSERT INTO {UNRELATED_TABLE}(id, code) VALUES(?, ?)",
        [(1, "LBL-1"), (2, "LBL-2"), (3, None)],
    )


def seed_legacy(path: str, variant: str, rows: int = 100_000) -> str:
    """Create a legacy archive of ``variant`` ('a' or 'b') with sample data."""
    con = engine.connect(path)
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute(schema.legacy_create(variant))
        for sql in schema.LEGACY_INDEXES_SQL:
            con.execute(sql)
        _create_unrelated(con)
        con.execute("COMMIT")

        con.execute("BEGIN IMMEDIATE")
        batch = []
        for i in range(1, rows + 1):
            # Every 5000th row has a NULL code so NOT NULL backfill is tested.
            code = None if i % 5000 == 0 else f"CD{i:07d}"
            status = schema.ACTIVE if i % 7 else "archived"
            if variant == "a":
                batch.append((i, code, status))
            else:
                batch.append((i, code, f"alias-{i}", status))
        if variant == "a":
            con.executemany(
                f"INSERT INTO {schema.TABLE}(id, code, status) "
                "VALUES(?, ?, ?)", batch)
        else:
            con.executemany(
                f"INSERT INTO {schema.TABLE}(id, code, legacy_alias, status) "
                "VALUES(?, ?, ?, ?)", batch)
        # Archived rows are outside the partial index, so duplicate codes are
        # legal there; include an explicit archived duplicate pair.
        if variant == "a":
            con.execute(
                f"INSERT INTO {schema.TABLE}(id, code, status) "
                "VALUES(?, 'DUPARC', 'archived')", (rows + 1,))
            con.execute(
                f"INSERT INTO {schema.TABLE}(id, code, status) "
                "VALUES(?, 'DUPARC', 'archived')", (rows + 2,))
        else:
            con.execute(
                f"INSERT INTO {schema.TABLE}(id, code, legacy_alias, status) "
                "VALUES(?, 'DUPARC', ?, 'archived')", (rows + 1, "x"))
            con.execute(
                f"INSERT INTO {schema.TABLE}(id, code, legacy_alias, status) "
                "VALUES(?, 'DUPARC', ?, 'archived')", (rows + 2, "y"))
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    finally:
        con.close()
    return path


def snapshot_master(con: sqlite3.Connection) -> dict[str, str]:
    """Return ``name -> sql`` for every schema object, for byte comparisons."""
    return dict(
        con.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE sql IS NOT NULL ORDER BY name"
        ).fetchall()
    )
