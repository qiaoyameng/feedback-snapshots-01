"""Locked-history net-value caliber migration for sqlite-utils.

Business rule
--------------
The legacy ledger stores ``qty``, ``rate`` and the net value saved under the
old caliber ``v1``::

    net_v1 = qty * rate

Row 1 is ``qty = 2, rate = 10`` and its saved net is ``20``.  The new caliber
``v2`` is::

    net_v2 = qty * (rate - 1)

The migration uses sqlite-utils' table-structure migration entry point,
``Database.table(...).transform``, for every structural rebuild.  The rebuild
preserves the historical primary-key ids and the foreign key from
``holdings.account_id`` to ``accounts.id``.

Data model
----------
``holdings`` ends up with two net columns:

* ``locked_net`` - the pre-migration saved net snapshot, written once on the
  first forward switch (row 1 -> 20; rows born after the switch stay NULL).
  It is never recomputed, so later qty edits or rollback display values can
  never overwrite the historical figure.
* ``net`` - the active caliber's current net.  In the v2 state it is a
  SQLite generated column ``qty * (rate - 1)``, so every future row (row 2:
  3 * (10 - 1) = 27) and every qty edit (row 1 qty 4 -> 4 * 9 = 36) is
  derived by the database itself.

Rollback rebuilds the table through ``transform`` with the v2 ``net`` column
dropped and replaced by a plain materialized column::

    net = COALESCE(locked_net, qty * rate)

Old records therefore keep their locked net (row 1 -> 20 even though qty was
later changed to 4) while records born in the new era are re-read with the
old expression (row 2 -> 3 * 10 = 30).  ``locked_net`` is retained through
the rollback as provenance.  Re-switching forward drops the rollback display
column and recreates the v2 generated column from the preserved ``qty`` and
``rate``; the lock column is copied verbatim, so the rollback-computed 30 for
row 2 is never mistaken for original history.

Every switch runs inside ``Database.atomic()`` and ``transform`` is itself
transactional, so a write failure during a rollback attempt rolls the whole
structural change back and leaves exactly one complete, usable table
structure.

Run the full narrated lifecycle with::

    .venv/bin/python net_caliber_migration.py
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

from sqlite_utils import Database

ACCOUNTS_TABLE = "accounts"
HOLDINGS_TABLE = "holdings"
META_TABLE = "caliber_meta"

ID_COLUMN = "id"
FK_COLUMN = "account_id"
QTY_COLUMN = "qty"
RATE_COLUMN = "rate"
NET_COLUMN = "net"
LOCKED_COLUMN = "locked_net"

STATE_LEGACY = "legacy"
STATE_V2 = "v2_new_caliber"
STATE_ROLLED_BACK = "v1_rolled_back"

META_STATE = "state"
META_LOCKED_IDS = "locked_ids"

CANONICAL_ORDER = [
    ID_COLUMN,
    FK_COLUMN,
    QTY_COLUMN,
    RATE_COLUMN,
    NET_COLUMN,
    LOCKED_COLUMN,
]

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "net_caliber.db"


def old_caliber_net(qty: float, rate: float) -> float:
    """Legacy report expression: ``qty * rate``."""
    return qty * rate


def new_caliber_net(qty: float, rate: float) -> float:
    """New report expression: ``qty * (rate - 1)``."""
    return qty * (rate - 1)


def open_database(path: str | Path) -> Database:
    """Open a database with foreign-key enforcement enabled."""
    db = Database(str(path))
    db.execute("PRAGMA foreign_keys=ON")
    return db


def create_legacy_database(path: str | Path) -> Database:
    """Create the pre-migration database described by the task.

    ``accounts`` is the parent table; ``holdings`` carries the foreign key to
    it and the legacy row 1 (qty 2, rate 10, saved net 20).
    """
    db = open_database(path)
    with db.atomic():
        db.execute(
            f"""
            CREATE TABLE {ACCOUNTS_TABLE} (
                {ID_COLUMN} INTEGER PRIMARY KEY,
                name TEXT NOT NULL
            )
            """
        )
        db.execute(
            f"""
            CREATE TABLE {HOLDINGS_TABLE} (
                {ID_COLUMN} INTEGER PRIMARY KEY,
                {FK_COLUMN} INTEGER NOT NULL
                    REFERENCES {ACCOUNTS_TABLE}({ID_COLUMN}),
                {QTY_COLUMN} REAL NOT NULL,
                {RATE_COLUMN} REAL NOT NULL,
                {NET_COLUMN} REAL
            )
            """
        )
        db.execute(
            f"INSERT INTO {ACCOUNTS_TABLE} ({ID_COLUMN}, name) "
            "VALUES (1, 'main-account')"
        )
        db.execute(
            f"INSERT INTO {HOLDINGS_TABLE} "
            f"({ID_COLUMN}, {FK_COLUMN}, {QTY_COLUMN}, {RATE_COLUMN}, "
            f"{NET_COLUMN}) VALUES (1, 1, 2, 10, 20)"
        )
    return db


def _ensure_meta_table(db: Database) -> None:
    db.execute(
        f"CREATE TABLE IF NOT EXISTS {META_TABLE} "
        "(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )


def get_meta(db: Database, key: str, default: Any = None) -> Any:
    row = db.execute(
        f"SELECT value FROM {META_TABLE} WHERE key = ?", [key]
    ).fetchone()
    return default if row is None else row[0]


def set_meta(db: Database, key: str, value: str) -> None:
    db.execute(
        f"INSERT OR REPLACE INTO {META_TABLE} (key, value) VALUES (?, ?)",
        [key, value],
    )


def holding_columns(db: Database) -> list[str]:
    # table_xinfo (unlike table_info) also lists virtual generated columns.
    return [
        row[1]
        for row in db.execute(f"PRAGMA table_xinfo({HOLDINGS_TABLE})").fetchall()
    ]


def net_column_is_generated(db: Database) -> bool:
    """Return True when ``net`` is a virtual/stored generated column."""
    rows = db.execute(f"PRAGMA table_xinfo({HOLDINGS_TABLE})").fetchall()
    for row in rows:
        # table_xinfo: cid, name, type, notnull, dflt_value, pk, hidden
        if row[1] == NET_COLUMN and row[6] in (2, 3):
            return True
    return False


def foreign_key_definitions(db: Database) -> list[tuple[Any, ...]]:
    return db.execute(f"PRAGMA foreign_key_list({HOLDINGS_TABLE})").fetchall()


def foreign_key_violations(db: Database) -> list[tuple[Any, ...]]:
    return db.execute("PRAGMA foreign_key_check").fetchall()


def stray_migration_tables(db: Database) -> list[str]:
    return [
        name
        for name in db.table_names()
        if name.startswith(f"{HOLDINGS_TABLE}_new_")
    ]


def locked_history(db: Database, row_id: int) -> float | None:
    row = db.execute(
        f"SELECT {LOCKED_COLUMN} FROM {HOLDINGS_TABLE} WHERE {ID_COLUMN} = ?",
        [row_id],
    ).fetchone()
    return None if row is None else row[0]


def current_new_reading(db: Database, row_id: int) -> float | None:
    """Evaluate the v2 caliber expression for one row from qty/rate."""
    row = db.execute(
        f"SELECT {QTY_COLUMN} * ({RATE_COLUMN} - 1) "
        f"FROM {HOLDINGS_TABLE} WHERE {ID_COLUMN} = ?",
        [row_id],
    ).fetchone()
    return None if row is None else row[0]


def old_report_rows(db: Database) -> dict[int, float]:
    """Legacy report interpretation.

    Archived rows are explained by their locked saved net; every other row is
    re-read with the old expression ``qty * rate``.
    """
    rows = db.execute(
        f"SELECT {ID_COLUMN}, COALESCE({LOCKED_COLUMN}, "
        f"{QTY_COLUMN} * {RATE_COLUMN}) AS old_net "
        f"FROM {HOLDINGS_TABLE} ORDER BY {ID_COLUMN}"
    ).fetchall()
    return {row[0]: row[1] for row in rows}


def stored_net_rows(db: Database) -> dict[int, float | None]:
    rows = db.execute(
        f"SELECT {ID_COLUMN}, {NET_COLUMN} FROM {HOLDINGS_TABLE} "
        f"ORDER BY {ID_COLUMN}"
    ).fetchall()
    return {row[0]: row[1] for row in rows}


def insert_new_era_row(
    db: Database, row_id: int, qty: float, rate: float, account_id: int = 1
) -> None:
    """Insert a post-migration row.

    In the v2 state ``net`` is generated, so the new caliber value is derived
    by SQLite (row 2: qty 3, rate 10 -> 27).
    """
    db.execute(
        f"INSERT INTO {HOLDINGS_TABLE} "
        f"({ID_COLUMN}, {FK_COLUMN}, {QTY_COLUMN}, {RATE_COLUMN}) "
        "VALUES (?, ?, ?, ?)",
        [row_id, account_id, qty, rate],
    )


def change_quantity(db: Database, row_id: int, qty: float) -> None:
    """Update qty; a generated ``net`` under v2 recomputes automatically."""
    db.execute(
        f"UPDATE {HOLDINGS_TABLE} SET {QTY_COLUMN} = ? "
        f"WHERE {ID_COLUMN} = ?",
        [qty, row_id],
    )


def add_generated_new_caliber_net(db: Database) -> None:
    db.execute(
        f"ALTER TABLE {HOLDINGS_TABLE} "
        f"ADD COLUMN {NET_COLUMN} REAL GENERATED ALWAYS AS "
        f"({QTY_COLUMN} * ({RATE_COLUMN} - 1)) VIRTUAL"
    )


def forward_migrate(db: Database) -> None:
    """Switch the table to the locked-history + v2-caliber structure.

    Idempotent and safe to repeat.  The lock snapshot is only taken from the
    original legacy ``net`` column on the first switch; later calls preserve
    ``locked_net`` verbatim and never re-lock display values.
    """
    columns = holding_columns(db)
    with db.atomic():
        _ensure_meta_table(db)
        if LOCKED_COLUMN not in columns:
            # First switch: the legacy saved-net column is rebuilt as the
            # write-once locked history via the sqlite-utils transform entry.
            db.table(HOLDINGS_TABLE).transform(
                rename={NET_COLUMN: LOCKED_COLUMN}
            )
            locked_ids = [
                row[0]
                for row in db.execute(
                    f"SELECT {ID_COLUMN} FROM {HOLDINGS_TABLE} ORDER BY {ID_COLUMN}"
                ).fetchall()
            ]
            set_meta(db, META_LOCKED_IDS, json.dumps(locked_ids))
            add_generated_new_caliber_net(db)
        elif not net_column_is_generated(db):
            # Re-switch after a rollback: the plain rollback display column is
            # discarded through transform and replaced by the v2 generated
            # column.  locked_net is copied untouched by the rebuild.
            db.table(HOLDINGS_TABLE).transform(drop={NET_COLUMN})
            add_generated_new_caliber_net(db)
        # Already in the v2 shape (locked column + generated net): nothing to
        # rebuild; repeating the switch must not touch the locks.
        set_meta(db, META_STATE, STATE_V2)


def rollback_to_legacy(db: Database, *, inject_write_failure: bool = False) -> None:
    """Return to the legacy report shape.

    The v2 generated ``net`` is dropped through ``transform`` and recreated as
    a plain materialized column holding
    ``COALESCE(locked_net, qty * rate)``.  Set ``inject_write_failure`` to
    simulate a failing write inside the rollback transaction; the whole
    switch then rolls back and the committed v2 structure remains the only
    usable table.
    """
    with db.atomic():
        _ensure_meta_table(db)
        if net_column_is_generated(db) or NET_COLUMN in holding_columns(db):
            db.table(HOLDINGS_TABLE).transform(drop={NET_COLUMN})
        db.execute(
            f"ALTER TABLE {HOLDINGS_TABLE} ADD COLUMN {NET_COLUMN} REAL"
        )
        # Rebuild once more through transform so the legacy report column
        # resumes its original position; locked_net trails as provenance.
        db.table(HOLDINGS_TABLE).transform(column_order=CANONICAL_ORDER)
        db.execute(
            f"UPDATE {HOLDINGS_TABLE} SET {NET_COLUMN} = "
            f"COALESCE({LOCKED_COLUMN}, {QTY_COLUMN} * {RATE_COLUMN})"
        )
        set_meta(db, META_STATE, STATE_ROLLED_BACK)
        if inject_write_failure:
            # Deterministic write failure: duplicate the historical id 1.  The
            # surrounding atomic block rolls the entire rollback back.
            db.execute(
                f"INSERT INTO {HOLDINGS_TABLE} "
                f"({ID_COLUMN}, {FK_COLUMN}, {QTY_COLUMN}, {RATE_COLUMN}) "
                "VALUES (1, 1, 1, 1)"
            )


def _close_quietly(db: Database | None) -> None:
    if db is not None:
        db.close()


def run_scenario(
    db_path: str | Path = DEFAULT_DB_PATH, *, echo: bool = True
) -> list[tuple[str, bool, str]]:
    """Execute the complete narrated lifecycle and assert every figure."""
    checks: list[tuple[str, bool, str]] = []

    def log(message: str) -> None:
        if echo:
            print(message)

    def check(label: str, actual: Any, expected: Any) -> None:
        if isinstance(expected, float) or isinstance(actual, float):
            ok = abs(float(actual) - float(expected)) < 1e-9
            detail = f"actual={actual!r} expected={expected!r}"
        else:
            ok = actual == expected
            detail = f"actual={actual!r} expected={expected!r}"
        checks.append((label, ok, detail))
        log(f"[{'PASS' if ok else 'FAIL'}] {label} -- {detail}")
        if not ok:
            raise AssertionError(f"{label}: {detail}")

    path = Path(db_path)
    db = create_legacy_database(path)
    reader: Database | None = None
    try:
        log("== Phase 0: legacy database (v1 caliber qty*rate) ==")
        legacy_row1_net = db.execute(
            f"SELECT {NET_COLUMN} FROM {HOLDINGS_TABLE} WHERE {ID_COLUMN} = 1"
        ).fetchone()[0]
        check("legacy row 1 saved net is 20", legacy_row1_net, 20)
        check("legacy old expression row 1", old_caliber_net(2, 10), 20)
        check("legacy FK points at accounts.id",
              foreign_key_definitions(db)[0][2:5],
              (ACCOUNTS_TABLE, FK_COLUMN, ID_COLUMN))

        log("== Phase 1: forward migration via sqlite-utils transform ==")
        forward_migrate(db)
        check("locked column present", LOCKED_COLUMN in holding_columns(db), True)
        check("net is v2 generated column", net_column_is_generated(db), True)
        check("row 1 locked history is 20", locked_history(db, 1), 20)
        check("row 1 v2 current expression at qty 2",
              current_new_reading(db, 1), new_caliber_net(2, 10))
        check("FK preserved after forward switch",
              foreign_key_definitions(db)[0][2:5],
              (ACCOUNTS_TABLE, FK_COLUMN, ID_COLUMN))
        check("foreign_key_check clean", foreign_key_violations(db), [])

        log("== Phase 2: new era row 2 (qty 3, rate 10) ==")
        insert_new_era_row(db, row_id=2, qty=3, rate=10)
        check("row 2 v2 net is 27 (generated)", stored_net_rows(db)[2], 27)
        check("row 2 has no locked history", locked_history(db, 2), None)
        check("row 1 locked still 20", locked_history(db, 1), 20)

        log("== Phase 3: change row 1 qty 2 -> 4 ==")
        change_quantity(db, row_id=1, qty=4)
        check("row 1 v2 current caliber is 36",
              current_new_reading(db, 1), 36)
        check("row 1 stored generated net is 36", stored_net_rows(db)[1], 36)
        check("row 1 locked history remains 20", locked_history(db, 1), 20)

        log("== Phase 4: rollback attempt with one injected write failure ==")
        try:
            rollback_to_legacy(db, inject_write_failure=True)
        except sqlite3.IntegrityError as exc:
            log(f"[EXPECTED] rollback write failed: {exc}")
        else:
            raise AssertionError("injected rollback failure did not raise")

        # A separate connection acts as an independent old reader.
        reader = open_database(path)
        check("failed rollback left only one holdings table",
              reader.table_names().count(HOLDINGS_TABLE), 1)
        check("no transform leftover tables", stray_migration_tables(reader), [])
        check("recovery kept v2 locked row 1 = 20",
              locked_history(reader, 1), 20)
        check("recovery kept v2 generated net row 1 = 36",
              stored_net_rows(reader)[1], 36)
        check("recovery kept v2 net row 2 = 27",
              stored_net_rows(reader)[2], 27)
        check("recovery kept row 2 unlocked", locked_history(reader, 2), None)
        check("recovery kept FK definition",
              foreign_key_definitions(reader)[0][2:5],
              (ACCOUNTS_TABLE, FK_COLUMN, ID_COLUMN))
        check("recovery foreign_key_check clean",
              foreign_key_violations(reader), [])
        check("meta state still v2 after failed rollback",
              get_meta(reader, META_STATE), STATE_V2)
        reader.close()
        reader = None

        log("== Phase 5: successful rollback to legacy report shape ==")
        rollback_to_legacy(db)
        check("rolled-back state recorded", get_meta(db, META_STATE),
              STATE_ROLLED_BACK)
        rows = db.execute(
            f"SELECT {ID_COLUMN}, {QTY_COLUMN}, {RATE_COLUMN}, {NET_COLUMN}, "
            f"{LOCKED_COLUMN}, {FK_COLUMN} FROM {HOLDINGS_TABLE} ORDER BY {ID_COLUMN}"
        ).fetchall()
        by_id = {row[0]: row for row in rows}
        check("row 1 qty/rate preserved (4, 10)",
              (by_id[1][1], by_id[1][2]), (4, 10))
        check("row 2 qty/rate preserved (3, 10)",
              (by_id[2][1], by_id[2][2]), (3, 10))
        check("row 1 old report net is 20", old_report_rows(db)[1], 20)
        check("row 2 old report re-read by old expression is 30",
              old_report_rows(db)[2], 30)
        check("row 1 materialized legacy net is 20",
              stored_net_rows(db)[1], 20)
        check("row 2 materialized legacy net is 30",
              stored_net_rows(db)[2], 30)
        check("row 1 lock column still traces to 20",
              locked_history(db, 1), 20)
        check("row 2 still has no lock", locked_history(db, 2), None)
        check("FK definition unchanged after rollback",
              foreign_key_definitions(db)[0][2:5],
              (ACCOUNTS_TABLE, FK_COLUMN, ID_COLUMN))
        check("foreign_key_check clean after rollback",
              foreign_key_violations(db), [])
        account_link = db.execute(
            f"SELECT h.{ID_COLUMN}, a.name FROM {HOLDINGS_TABLE} h "
            f"JOIN {ACCOUNTS_TABLE} a ON a.{ID_COLUMN} = h.{FK_COLUMN} "
            f"ORDER BY h.{ID_COLUMN}"
        ).fetchall()
        check("FK pointers still resolve to main-account",
              account_link, [(1, "main-account"), (2, "main-account")])

        log("== Phase 6: switch forward again, repeated execution ==")
        forward_migrate(db)
        check("re-forward state is v2", get_meta(db, META_STATE), STATE_V2)
        check("re-forward row 1 lock still 20", locked_history(db, 1), 20)
        check("re-forward row 2 lock not poisoned by rollback 30",
              locked_history(db, 2), None)
        check("re-forward row 1 v2 net restored to 36",
              stored_net_rows(db)[1], 36)
        check("re-forward row 2 v2 net restored to 27",
              stored_net_rows(db)[2], 27)
        check("locked id provenance stays [1]",
              json.loads(get_meta(db, META_LOCKED_IDS)), [1])
        check("FK preserved after re-forward",
              foreign_key_definitions(db)[0][2:5],
              (ACCOUNTS_TABLE, FK_COLUMN, ID_COLUMN))
        check("foreign_key_check clean after re-forward",
              foreign_key_violations(db), [])

        forward_migrate(db)
        check("repeat forward row 1 lock remains 20",
              locked_history(db, 1), 20)
        check("repeat forward row 2 lock remains NULL",
              locked_history(db, 2), None)
        check("repeat forward row 1 net 36", stored_net_rows(db)[1], 36)
        check("repeat forward row 2 net 27", stored_net_rows(db)[2], 27)
        check("no transform leftover tables at end",
              stray_migration_tables(db), [])

        log("== All lifecycle checks passed ==")
    finally:
        _close_quietly(reader)
        db.close()
    return checks


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the locked-history net-value caliber migration scenario."
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help=f"SQLite database path (default: {DEFAULT_DB_PATH})",
    )
    parser.add_argument("--quiet", action="store_true", help="Suppress transcript")
    args = parser.parse_args(argv)

    for suffix in ("", "-wal", "-shm"):
        sidecar = Path(str(args.db) + suffix)
        if sidecar.exists():
            sidecar.unlink()

    try:
        checks = run_scenario(args.db, echo=not args.quiet)
    except Exception as exc:  # noqa: BLE001 - CLI reports any scenario failure
        print(f"SCENARIO FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    failed = [label for label, ok, _ in checks if not ok]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} checks passed")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
