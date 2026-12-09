"""Command line entry point for operating the station-history ledger.

Examples::

    python -m station_ledger.cli seed --reports 24
    python -m station_ledger.cli upgrade
    python -m station_ledger.cli backfill --batch-size 500
    python -m station_ledger.cli correct --kind handover --name "North Yard" \\
        --station 3 --start 2021-07-01 --end 2021-12-01
    python -m station_ledger.cli verify

The CLI uses a SQLite file so state survives between invocations; tests and
the demo use in-memory connections directly.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime

import sqlalchemy as sa

from . import backfill
from . import corrections
from . import db
from . import invariants
from . import seed


def _parse_date(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _engine(args):
    return sa.create_engine(f"sqlite:///{args.database}")


def cmd_seed(args) -> int:
    engine = _engine(args)
    with engine.connect() as conn:
        config = db.alembic_config(conn)
        config.set_main_option("sqlalchemy.url", f"sqlite:///{args.database}")
        from alembic import command

        command.upgrade(config, "0002_history")
        info = seed.seed(conn, reports=args.reports)
        print(f"seeded {info['facts']} facts in {info['reports']} reports")
    return 0


def cmd_upgrade(args) -> int:
    engine = _engine(args)
    with engine.connect() as conn:
        config = db.alembic_config(conn)
        config.set_main_option("sqlalchemy.url", f"sqlite:///{args.database}")
        from alembic import command

        command.upgrade(config, args.revision)
        print(f"database at {db.current(conn)}")
    return 0


def cmd_downgrade(args) -> int:
    engine = _engine(args)
    with engine.connect() as conn:
        config = db.alembic_config(conn)
        config.set_main_option("sqlalchemy.url", f"sqlite:///{args.database}")
        from alembic import command

        command.downgrade(config, args.revision)
        print(f"database at {db.current(conn)}")
    return 0


def cmd_backfill(args) -> int:
    engine = _engine(args)
    with engine.connect() as conn:
        run_id, stats = backfill.run(
            conn,
            batch_size=args.batch_size,
            interrupt_after=args.interrupt_after,
        )
        print(f"run {run_id}: {stats}")
    return 0


def cmd_resume(args) -> int:
    engine = _engine(args)
    with engine.connect() as conn:
        run_id, stats = backfill.resume_run(
            conn, args.run_id, batch_size=args.batch_size
        )
        print(f"run {run_id}: {stats}")
    return 0


def cmd_correct(args) -> int:
    engine = _engine(args)
    with engine.connect() as conn:
        correction_id = corrections.record_correction(
            conn,
            kind=args.kind,
            name=args.name,
            station_id=args.station,
            start=_parse_date(args.start),
            end=_parse_date(args.end) if args.end else None,
        )
        conn.commit()
        result = corrections.apply_correction(conn, correction_id)
        print(
            f"correction {correction_id}: "
            f"{len(result['changed_facts'])} facts changed, "
            f"{len(result['issued_reports'])} reports re-issued"
        )
    return 0


def cmd_verify(args) -> int:
    engine = _engine(args)
    with engine.connect() as conn:
        problems = invariants.contradictions(conn)
        name_only = invariants.current_name_never_used(conn)
        print(f"contradictory bindings: {len(problems)}")
        print(f"bindings justified only by the current name: {len(name_only)}")
    return 0 if not problems and not name_only else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="station_ledger")
    parser.add_argument("--database", default="station_ledger.db")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("seed", help="write a demo ledger at the old schema")
    p.add_argument("--reports", type=int, default=24)
    p.set_defaults(func=cmd_seed)

    p = sub.add_parser("upgrade", help="run migrations to a revision")
    p.add_argument("--revision", default="head")
    p.set_defaults(func=cmd_upgrade)

    p = sub.add_parser("downgrade", help="roll back to a revision")
    p.add_argument("--revision", required=True)
    p.set_defaults(func=cmd_downgrade)

    p = sub.add_parser("backfill", help="backfill historical bindings")
    p.add_argument("--batch-size", type=int, default=500)
    p.add_argument("--interrupt-after", type=int, default=None)
    p.set_defaults(func=cmd_backfill)

    p = sub.add_parser("resume", help="resume an interrupted backfill")
    p.add_argument("--run-id", type=int, required=True)
    p.add_argument("--batch-size", type=int, default=500)
    p.set_defaults(func=cmd_resume)

    p = sub.add_parser("correct", help="record and apply a correction")
    p.add_argument("--kind", required=True)
    p.add_argument("--name", required=True)
    p.add_argument("--station", type=int, required=True)
    p.add_argument("--start", required=True)
    p.add_argument("--end", default=None)
    p.set_defaults(func=cmd_correct)

    p = sub.add_parser("verify", help="check ledger invariants")
    p.set_defaults(func=cmd_verify)

    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
