"""Independent-connection verification of schema, plans and constraints.

Every helper opens (or is given) a connection that is separate from the one
running the migration, mirroring how a real application reader would observe
the database.
"""

from __future__ import annotations

import sqlite3

from . import schema

EXPRESSION_QUERY = (
    f"SELECT * FROM {schema.TABLE} WHERE lower(code) = ? "
    f"AND status = '{schema.ACTIVE}'"
)
PLAIN_QUERY = f"SELECT * FROM {schema.TABLE} WHERE code = ?"
FILTER_QUERY = (
    f"SELECT count(*) FROM {schema.TABLE} WHERE status = '{schema.ACTIVE}'"
)


def columns_of(con: sqlite3.Connection, table: str = schema.TABLE) -> tuple[str, ...]:
    return tuple(r[1] for r in con.execute(f'PRAGMA table_info("{table}")'))


def index_names(con: sqlite3.Connection, table: str = schema.TABLE) -> set[str]:
    return {
        r[1]
        for r in con.execute(f"PRAGMA index_list({table})")
        if not r[1].startswith("sqlite_")
    }


def master_sql(con: sqlite3.Connection, name: str) -> str | None:
    row = con.execute(
        "SELECT sql FROM sqlite_master WHERE name=?", (name,)
    ).fetchone()
    return row[0] if row else None


def row_count(con: sqlite3.Connection) -> int:
    return con.execute(f"SELECT count(*) FROM {schema.TABLE}").fetchone()[0]


def expression_query_uses_index(con: sqlite3.Connection) -> tuple[bool, str]:
    plan = con.execute(
        "EXPLAIN QUERY PLAN " + EXPRESSION_QUERY, ("cd1",)
    ).fetchall()
    text = " ".join(step[3] for step in plan)
    return (schema.EXPRESSION_INDEX in text), text


def plain_query_uses_index(con: sqlite3.Connection) -> tuple[bool, str]:
    plan = con.execute(
        "EXPLAIN QUERY PLAN " + PLAIN_QUERY, ("CD1",)
    ).fetchall()
    text = " ".join(step[3] for step in plan)
    return (schema.PLAIN_INDEX in text), text


def active_filter_count(con: sqlite3.Connection) -> int:
    return con.execute(FILTER_QUERY).fetchone()[0]


def try_insert(con: sqlite3.Connection, sql: str, params: tuple) -> str:
    """Return ``'ok'`` or the IntegrityError message; never leaves a row."""
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute(sql, params)
    except sqlite3.IntegrityError as exc:
        con.execute("ROLLBACK")
        return str(exc)
    else:
        con.execute("ROLLBACK")
        return "ok"


def legal_insert_accepted(con: sqlite3.Connection) -> bool:
    return try_insert(
        con,
        f"INSERT INTO {schema.TABLE}(code, status) VALUES(?, '{schema.ACTIVE}')",
        ("NEWCODE1",),
    ) == "ok"


def null_rejected(con: sqlite3.Connection) -> bool:
    return "NOT NULL" in try_insert(
        con,
        f"INSERT INTO {schema.TABLE}(code, status) VALUES(NULL, "
        f"'{schema.ACTIVE}')",
        (),
    )


def bad_shape_rejected(con: sqlite3.Connection, bad: str = "lowercase") -> bool:
    return schema.SHAPE_CHECK_NAME in try_insert(
        con,
        f"INSERT INTO {schema.TABLE}(code, status) VALUES(?, "
        f"'{schema.ACTIVE}')",
        (bad,),
    )


def active_duplicate_rejected(
    con: sqlite3.Connection, existing_active_code: str
) -> bool:
    """An exact duplicate of an active code must hit the partial unique index.

    The index keys on ``lower(code)`` *and* the raw ``code`` token (the
    single-quoted ``'code'`` is coerced to the column), so only an exact
    active duplicate collides; a merely case-different code is distinct.
    """
    return "UNIQUE" in try_insert(
        con,
        f"INSERT INTO {schema.TABLE}(code, status) VALUES(?, "
        f"'{schema.ACTIVE}')",
        (existing_active_code,),
    )


def case_different_active_allowed(
    con: sqlite3.Connection, existing_active_code: str
) -> bool:
    """A case-different active code is a distinct key and must be accepted."""
    return try_insert(
        con,
        f"INSERT INTO {schema.TABLE}(code, status) VALUES(?, "
        f"'{schema.ACTIVE}')",
        (existing_active_code.lower(),),
    ) == "ok"


def archived_duplicate_allowed(
    con: sqlite3.Connection, existing_code: str
) -> bool:
    """Same code is fine when the partial-index predicate does not match."""
    return try_insert(
        con,
        f"INSERT INTO {schema.TABLE}(code, status) VALUES(?, 'archived')",
        (existing_code,),
    ) == "ok"
