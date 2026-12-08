"""Hard-crash simulation and restart-recovery helpers for SQLite batch copies.

A crash between the batch rebuild's ``CREATE TABLE _alembic_tmp_*`` / copy
and the final drop+rename leaves the stale temp table behind.  The recovery
path reconciles those stale temp tables before retrying the Alembic run in a
fresh process.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path

from .runner import list_tables


def stale_temp_tables(db_path: Path | str) -> list[str]:
    return [
        name
        for name in list_tables(db_path)
        if name.startswith("_alembic_tmp_")
    ]


def recover_stale_temp(db_path: Path | str) -> list[str]:
    """Drop leftover ``_alembic_tmp_*`` tables from an interrupted rebuild.

    Only temp tables whose canonical original table (the name after the
    ``_alembic_tmp_`` prefix) is present are removed; this matches Alembic's
    own temp naming (``_alembic_tmp_<table>``, truncated to 50 chars).
    """

    db_path = Path(db_path)
    removed: list[str] = []
    conn = sqlite3.connect(str(db_path), timeout=60.0)
    try:
        for temp in stale_temp_tables(db_path):
            original = temp[len("_alembic_tmp_") :]
            has_original = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (original,),
                ).fetchone()
                is not None
            )
            if not has_original:
                # The original is gone too; the temp may be the only copy.
                # Do not destroy data automatically; report it instead.
                continue
            conn.execute(f'DROP TABLE "{temp}"')
            removed.append(temp)
        conn.commit()
    finally:
        conn.close()
    return removed


def simulate_batch_crash(
    db_path: Path | str,
    table: str,
    *,
    temp_ddl: str,
    copy_sql: str,
) -> None:
    """Execute the first half of a batch rebuild then exit hard.

    The process exits via ``os._exit`` immediately after the copy so no cleanup
    or rename runs, exactly like a killed migration runner.
    """

    conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        conn.execute("BEGIN")
        conn.execute(temp_ddl)
        conn.execute(copy_sql)
        conn.commit()
    finally:
        conn.close()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(2)


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    crash = sub.add_parser("crash-sim", help="simulate a hard crash mid batch copy")
    crash.add_argument("--db", required=True)
    crash.add_argument("--table", required=True)
    crash.add_argument("--temp-ddl", required=True)
    crash.add_argument("--copy-sql", required=True)

    recover = sub.add_parser("recover", help="drop stale _alembic_tmp_* tables")
    recover.add_argument("--db", required=True)

    args = parser.parse_args(argv)
    if args.command == "crash-sim":
        simulate_batch_crash(args.db, args.table, temp_ddl=args.temp_ddl, copy_sql=args.copy_sql)
        return 0
    if args.command == "recover":
        removed = recover_stale_temp(args.db)
        print({"removed": removed})
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(_main())
