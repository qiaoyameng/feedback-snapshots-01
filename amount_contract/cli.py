"""Command-line acceptance runner for the amount warehouse contract.

Examples::

    python -m amount_contract.cli --db .work/acceptance.sqlite
    python -m amount_contract.cli --postgres-offline
    python -m amount_contract.cli --large --limit 100000

Exit code 0 means every requested invariant passed.  The runner prints a
JSON report so results can be archived and compared across runs.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import sqlalchemy as sa

from alembic import command
from alembic.config import Config

from amount_contract.audit import verify_history
from amount_contract.checks import assert_large_acceptance, assert_seed_acceptance
from amount_contract.contract import LEGACY_ROW_VERSION, select_source_rows
from amount_contract.ingest import (
    apply_correction,
    ingest_staging,
    insert_rows,
    read_contract,
    read_contract_count,
    read_source_backup,
    stage_correction,
    stage_supplement,
)
from amount_contract.rows import (
    RowSpec,
    build_staging_row,
    dataset_checksum,
    generate_large_dataset,
)

ROOT = Path(__file__).resolve().parent.parent


def alembic_config(database_url: str) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", database_url)
    return cfg


def upgrade(database_url: str) -> None:
    command.upgrade(alembic_config(database_url), "head")


def downgrade(database_url: str, revision: str) -> None:
    command.downgrade(alembic_config(database_url), revision)


def sqlite_url(path: Path) -> str:
    if path.exists():
        path.unlink()
    return f"sqlite:///{path}"


def make_engine(database_url: str) -> sa.Engine:
    return sa.create_engine(database_url, future=True)


FIXTURE_ROWS: tuple[RowSpec, ...] = (
    RowSpec(
        message_id="legacy-exact-minor",
        amount_minor=12_345,
        native_value="123.45",
        native_carriers="origin,value,unit,evidence",
    ),
    RowSpec(
        message_id="legacy-exact-decimal",
        amount_minor=123_456,
        amount_text="1234.56",
        amount_carriers="decimal",
        native_value="1234.56",
        native_carriers="origin,value,unit,evidence",
    ),
    RowSpec(
        message_id="legacy-absent-tail",
        amount_carriers="minor",
        amount_minor=None,
        currency_state="absent",
        row_version_state="absent",
    ),
    RowSpec(
        message_id="legacy-null-amount",
        amount_minor=None,
        amount_carriers="minor",
        native_carriers="",
    ),
    RowSpec(
        message_id="legacy-null-currency",
        amount_minor=500,
        currency_state="null",
        native_carriers="",
    ),
    RowSpec(
        message_id="legacy-over-precise",
        amount_minor=100,
        amount_text="1.001",
        amount_carriers="decimal",
    ),
    RowSpec(
        message_id="legacy-native-conflict",
        amount_minor=100,
        native_value="1.01",
        native_carriers="origin,value,unit,evidence",
    ),
    RowSpec(
        message_id="legacy-unknown-epoch",
        amount_minor=600,
        row_version=9,
    ),
    RowSpec(
        message_id="legacy-to-correct",
        amount_minor=10_000,
        native_value="100.00",
        native_carriers="origin,value,unit,evidence",
    ),
    RowSpec(
        message_id="legacy-to-break",
        amount_minor=10_000,
        native_value="100.00",
        native_carriers="origin,value,unit,evidence",
    ),
    RowSpec(
        message_id="legacy-sibling",
        amount_minor=10_000,
        native_value="100.00",
        native_carriers="origin,value,unit,evidence",
    ),
    RowSpec(
        message_id="legacy-null-superseded",
        amount_minor=10_000,
        native_value="100.00",
        native_carriers="origin,value,unit,evidence",
    ),
    RowSpec(
        message_id="mixed-same-id",
        amount_minor=20_000,
        native_value="200.00",
        native_carriers="origin,value,unit,evidence",
    ),
    RowSpec(
        message_id="new-exact",
        amount_minor=90_000,
        amount_text="900.00",
        amount_carriers="minor,decimal",
        row_version=2,
        native_value="900.00",
        native_carriers="origin,value,unit,evidence",
    ),
    RowSpec(
        message_id="new-missing-amount",
        amount_carriers="",
        row_version=2,
    ),
    RowSpec(
        message_id="new-null-amount",
        amount_minor=None,
        amount_carriers="minor",
        row_version=2,
        native_carriers="",
    ),
    RowSpec(
        message_id="new-junk-amount",
        amount_minor=100,
        amount_text="1e3",
        amount_carriers="decimal",
        row_version=2,
    ),
    RowSpec(
        message_id="new-null-currency",
        amount_minor=100,
        currency_state="null",
        row_version=2,
        native_carriers="",
    ),
    RowSpec(
        message_id="new-native-missing",
        amount_minor=100,
        row_version=2,
    ),
    RowSpec(
        message_id="new-native-conflict",
        amount_minor=100,
        native_value="1.01",
        native_carriers="origin,value,unit,evidence",
        row_version=2,
    ),
)


def seed_fixture(conn: sa.Connection) -> None:
    old_rows = [
        build_staging_row(spec, generation="old")
        for spec in FIXTURE_ROWS
        if not spec.message_id.startswith("new-")
    ]
    new_rows = [
        build_staging_row(spec, generation="new")
        for spec in FIXTURE_ROWS
        if spec.message_id
        in {"new-exact", "new-missing-amount", "new-null-amount",
            "new-junk-amount", "new-null-currency", "new-native-missing",
            "new-native-conflict"}
    ]
    insert_rows(conn, "source_message_old", old_rows)
    insert_rows(conn, "source_message_new", new_rows)


def populate(database_url: str) -> None:
    upgrade(database_url)
    engine = make_engine(database_url)
    with engine.begin() as conn:
        seed_fixture(conn)


def submit_correction(
    conn: sa.Connection,
    *,
    correction_id: str,
    message_id: str,
    expected_row_version: int,
    payload: dict[str, Any],
):
    stage_correction(
        conn,
        correction_id=correction_id,
        message_id=message_id,
        expected_row_version=expected_row_version,
        payload=payload,
    )
    evaluation, _ = apply_correction(
        conn, correction_id=correction_id, read_source_before=0
    )
    return evaluation


def run_seed(path: Path) -> dict[str, Any]:
    database_url = sqlite_url(path)
    populate(database_url)
    engine = make_engine(database_url)
    with engine.begin() as conn:
        old_report = ingest_staging(conn, generation="old", run_id="seed-old")
        new_report = ingest_staging(conn, generation="new", run_id="seed-new")
        supplement = stage_supplement(
            conn,
            correction_id="c-0-mixed-supplement",
            message_id="mixed-same-id",
            expected_row_version=1,
            generation="new",
            payload={
                "message_id": "mixed-same-id",
                "amount_carriers": "minor,decimal",
                "amount_minor": "20000",
                "amount_decimal": "200.00",
                "currency_present": 1,
                "currency_code": "CNY",
                "row_version_present": 1,
                "row_version": 2,
                "native_carriers": "origin,value,unit,evidence",
                "native_value": "200.00",
                "native_unit": "CNY",
                "native_evidence": "supplement-receipt",
            },
        )
        accepted = submit_correction(
            conn,
            correction_id="c-1-accepted",
            message_id="legacy-to-correct",
            expected_row_version=LEGACY_ROW_VERSION,
            payload={"amount_minor": 10_100},
        )
        agreeing_supplement = stage_supplement(
            conn,
            correction_id="c-1b-agreeing-supplement",
            message_id="legacy-to-correct",
            expected_row_version=2,
            generation="new",
            payload={
                "message_id": "legacy-to-correct",
                "amount_carriers": "minor,decimal",
                "amount_minor": "10100",
                "amount_decimal": "101.00",
                "currency_present": 1,
                "currency_code": "CNY",
                "row_version_present": 1,
                "row_version": 2,
                "native_carriers": "origin,value,unit,evidence",
                "native_value": "101.00",
                "native_unit": "CNY",
                "native_evidence": "supplement-receipt",
            },
        )
        conflicting_supplement = stage_supplement(
            conn,
            correction_id="c-1c-conflicting-supplement",
            message_id="legacy-exact-minor",
            expected_row_version=1,
            generation="new",
            payload={
                "message_id": "legacy-exact-minor",
                "amount_carriers": "minor,decimal",
                "amount_minor": "12346",
                "amount_decimal": "123.46",
                "currency_present": 1,
                "currency_code": "CNY",
                "row_version_present": 1,
                "row_version": 2,
                "native_carriers": "origin,value,unit,evidence",
                "native_value": "123.46",
                "native_unit": "CNY",
                "native_evidence": "supplement-receipt",
            },
        )
        rejected_currency = submit_correction(
            conn,
            correction_id="c-2-currency",
            message_id="legacy-to-break",
            expected_row_version=LEGACY_ROW_VERSION,
            payload={"currency_code": "USD"},
        )
        rejected_null_superseded = submit_correction(
            conn,
            correction_id="c-3-null-superseded",
            message_id="legacy-null-superseded",
            expected_row_version=LEGACY_ROW_VERSION,
            payload={"amount_minor": 10_200, "superseded_amount_minor": None},
        )
        envelope_break = submit_correction(
            conn,
            correction_id="c-3b-envelope",
            message_id="legacy-null-superseded",
            expected_row_version=LEGACY_ROW_VERSION,
            payload={"amount_minor": 1_000_000_000_000},
        )
        rejected_noop = submit_correction(
            conn,
            correction_id="c-4-noop",
            message_id="legacy-sibling",
            expected_row_version=LEGACY_ROW_VERSION,
            payload={"amount_minor": 10_000},
        )
        stale = submit_correction(
            conn,
            correction_id="c-5-stale",
            message_id="legacy-to-correct",
            expected_row_version=LEGACY_ROW_VERSION,
            payload={"amount_minor": 10_200},
        )
        mixed = read_contract(conn, "mixed-same-id")
        corrected = read_contract(conn, "legacy-to-correct")
        sibling = read_contract(conn, "legacy-sibling")
        new_contract = read_contract(conn, "new-exact")
        history = verify_history(
            conn, message_id="legacy-to-correct", expected_original_amount=10_000
        )
        result = {
            "database": str(path),
            "old_ingest": old_report.to_dict(),
            "new_ingest": new_report.to_dict(),
            "mixed_epoch_supplement": supplement.as_dict(),
            "agreeing_supplement": agreeing_supplement.as_dict(),
            "conflicting_supplement": conflicting_supplement.as_dict(),
            "corrections": {
                "accepted": accepted.as_dict(),
                "currency_violation": rejected_currency.as_dict(),
                "null_superseded": rejected_null_superseded.as_dict(),
                "envelope_violation": envelope_break.as_dict(),
                "noop": rejected_noop.as_dict(),
                "stale": stale.as_dict(),
            },
            "corrected_row": corrected,
            "mixed_row": mixed,
            "sibling_row": sibling,
            "new_epoch_row": new_contract,
            "history": history,
        }
    downgrade(database_url, "0001_legacy_warehouse")
    with engine.connect() as conn:
        archived = read_source_backup(conn, "legacy-to-correct")
        tables_after_downgrade = sorted(sa.inspect(conn).get_table_names())
        result["downgrade"] = {
            "archived_signed_value": archived,
            "tables": tables_after_downgrade,
            "contract_present": "amount_contract" in tables_after_downgrade,
        }
    assert_seed_acceptance(result)
    return result


def run_large(
    path: Path, *, limit: int, corrections: int, seed: int
) -> dict[str, Any]:
    rows, correction_data = generate_large_dataset(
        count=limit, corrections=corrections, seed=seed
    )
    database_url = sqlite_url(path)
    upgrade(database_url)
    engine = make_engine(database_url)
    with engine.begin() as conn:
        insert_rows(
            conn,
            "source_message_old",
            [build_staging_row(spec, generation="old") for spec in rows],
        )
        full_report = ingest_staging(
            conn, generation="old", run_id="large-full"
        )
        total = len(rows)
        before_full = read_contract_count(conn)
    target_ids = [item["message_id"] for item in correction_data]
    local_ids = sorted(set(target_ids))
    with engine.connect() as conn:
        before = {mid: read_contract(conn, mid) for mid in local_ids}
    traced: list[str] = []

    def before_cursor_execute(
        conn, cursor, statement, parameters, context, executemany
    ):
        traced.append(statement)

    with engine.begin() as conn:
        sa.event.listen(conn, "before_cursor_execute", before_cursor_execute)
        refreshed = ingest_staging(
            conn,
            generation="old",
            message_ids=local_ids,
            source_rows=total,
            run_id="large-local-revalidation",
        )
        sa.event.remove(conn, "before_cursor_execute", before_cursor_execute)
        local_read = refreshed.rows_read
        refreshed_read = refreshed.rows_read
        before_refresh = before
        after_refresh = {mid: read_contract(conn, mid) for mid in local_ids}
        after_full = read_contract_count(conn)
    source_sql = [
        statement for statement in traced if "source_message_old" in statement
    ]
    full_scans = [
        statement
        for statement in source_sql
        if "COUNT(*)" in statement or statement.strip().endswith("source_message_old")
    ]
    from amount_contract.ingest import apply_inbox

    with engine.begin() as conn:
        before_correction = {
            item["message_id"]: read_contract(conn, item["message_id"])
            for item in correction_data
        }
        report, correction_reads = apply_inbox(
            conn, corrections=correction_data, run_id="large-corrections"
        )
        after_correction = {
            item["message_id"]: read_contract(conn, item["message_id"])
            for item in correction_data
        }
        history_id = next(
            item["message_id"]
            for item in correction_data
            if item["expected"] == "accepted"
            and before_correction[item["message_id"]]["amount_minor"] > 0
        )
        history = verify_history(
            conn,
            message_id=history_id,
            expected_original_amount=before_correction[history_id]["amount_minor"],
        )

    changed_ids = set()
    for item in correction_data:
        if item["expected"] in {"accepted", "noop", "negative_or_accepted"}:
            changed_ids.add(item["message_id"])
    untouched_neighbors = {
        mid
        for mid in local_ids
        if before_correction[mid] == after_correction[mid]
    }
    ratio = total / max(local_read + refreshed.contract_rows_read, 1)
    result = {
        "database": str(path),
        "source_rows": total,
        "full_import": {
            "rows_read": total,
            "accepted": full_report.accepted,
            "review": full_report.review,
            "rejected": full_report.rejected,
        },
        "local_revalidation": {
            "rows_read": local_read + refreshed.contract_rows_read,
            "source_rows_read": refreshed.rows_read,
            "contract_rows_read": refreshed.contract_rows_read,
            "fraction_of_full": (
                local_read + refreshed.contract_rows_read
            )
            / total,
            "full_import_multiple": ratio,
            "below_one_fifth": (local_read + refreshed.contract_rows_read)
            < total / 5,
            "accepted": refreshed.accepted,
            "review": refreshed.review,
            "rejected": refreshed.rejected,
            "refreshed_rows_read": refreshed_read,
            "non_target_rows_untouched": sum(
                1
                for mid in local_ids
                if before_refresh.get(mid) == after_refresh.get(mid)
            ),
            "source_statements": source_sql,
            "full_scan_statements": full_scans,
            "contract_rows_before": before_full,
            "contract_rows_after": after_full,
        },
        "corrections": {
            "accepted": report.accepted,
            "review": report.review,
            "rejected": report.rejected,
            "target_rows_read": correction_reads,
            "decisions": report.decisions,
            "changed_target_count": len(changed_ids),
            "rejected_do_not_change_neighbours": all(
                before_correction[mid] == after_correction[mid]
                for mid in local_ids
                if mid not in changed_ids
            ),
            "unchanged_neighbour_count": len(untouched_neighbors),
            "rejected_neighbours_unchanged": all(
                before_correction[mid] == after_correction[mid]
                for mid, decision in zip(
                    [item["message_id"] for item in correction_data],
                    report.decisions,
                )
                if decision["disposition"] == "rejected"
            ),
        },
        "signed_history": history,
        "checksum": dataset_checksum(rows),
    }
    if not result["local_revalidation"]["below_one_fifth"]:
        raise AssertionError("selective revalidation did not stay under one fifth")
    if not result["corrections"]["rejected_do_not_change_neighbours"]:
        raise AssertionError("a rejected correction changed a neighbour")
    if not result["corrections"]["rejected_neighbours_unchanged"]:
        raise AssertionError("a rejected correction changed its target")
    assert_large_acceptance(
        result, expected_rows=limit, expected_local_rows=len(local_ids)
    )
    return result


def run_postgres_offline() -> dict[str, Any]:
    """Generate PostgreSQL SQL for upgrade and downgrade without connecting."""

    env = dict(os.environ)
    env["AMOUNT_CONTRACT_URL"] = "postgresql://u:p@localhost/db"

    def generate(revision: str, operation: str) -> dict[str, Any]:
        argv = [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            str(ROOT / "alembic.ini"),
        ]
        if operation == "upgrade":
            argv += ["upgrade", revision, "--sql"]
        else:
            argv += ["downgrade", revision, "--sql"]
        result = subprocess.run(
            argv, cwd=ROOT, env=env, text=True, capture_output=True
        )
        return {
            "returncode": result.returncode,
            "stderr": result.stderr,
            "sql": result.stdout,
        }

    upgrade_sql = generate("head", "upgrade")
    downgrade_sql = generate("head:0001_legacy_warehouse", "downgrade")
    if upgrade_sql["returncode"] or downgrade_sql["returncode"]:
        raise RuntimeError(
            "PostgreSQL offline generation failed: "
            f"{upgrade_sql['stderr']} {downgrade_sql['stderr']}"
        )
    return {
        "url": env["AMOUNT_CONTRACT_URL"],
        "upgrade_statements": len(upgrade_sql["sql"].splitlines()),
        "downgrade_statements": len(downgrade_sql["sql"].splitlines()),
        "upgrade_sql": upgrade_sql["sql"],
        "downgrade_sql": downgrade_sql["sql"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=str(ROOT / ".work" / "acceptance.sqlite"))
    parser.add_argument("--large", action="store_true")
    parser.add_argument("--limit", type=int, default=100_000)
    parser.add_argument("--corrections", type=int, default=317)
    parser.add_argument("--seed", type=int, default=20261209)
    parser.add_argument("--postgres-offline", action="store_true")
    parser.add_argument("--output")
    args = parser.parse_args(argv)
    path = Path(args.db)
    path.parent.mkdir(parents=True, exist_ok=True)
    if args.postgres_offline:
        result = run_postgres_offline()
    elif args.large:
        result = run_large(
            path,
            limit=args.limit,
            corrections=args.corrections,
            seed=args.seed,
        )
    else:
        result = run_seed(path)
    text = json.dumps(result, indent=2, sort_keys=True, default=str)
    if args.output:
        Path(args.output).write_text(text + "\n")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
