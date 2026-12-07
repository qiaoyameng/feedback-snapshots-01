import json
import subprocess
import sys
from pathlib import Path

import pytest

from net_caliber_migration import (
    CANONICAL_ORDER,
    HOLDINGS_TABLE,
    META_LOCKED_IDS,
    META_STATE,
    STATE_V2,
    STATE_ROLLED_BACK,
    change_quantity,
    create_legacy_database,
    foreign_key_definitions,
    foreign_key_violations,
    forward_migrate,
    get_meta,
    holding_columns,
    insert_new_era_row,
    locked_history,
    net_column_is_generated,
    old_report_rows,
    open_database,
    rollback_to_legacy,
    run_scenario,
    stored_net_rows,
    stray_migration_tables,
)
from sqlite_utils.utils import sqlite3

REPO_ROOT = Path(__file__).resolve().parents[1]


def _advance_to_v2_with_two_rows(path: Path):
    db = create_legacy_database(path)
    forward_migrate(db)
    insert_new_era_row(db, row_id=2, qty=3, rate=10)
    change_quantity(db, row_id=1, qty=4)
    return db


def test_legacy_seed_matches_the_prompt_numbers(tmp_path):
    path = tmp_path / "legacy.db"
    db = create_legacy_database(path)
    try:
        rows = db.execute(
            f"SELECT id, account_id, qty, rate, net FROM {HOLDINGS_TABLE} ORDER BY id"
        ).fetchall()
        assert rows == [(1, 1, 2.0, 10.0, 20.0)]
        assert foreign_key_definitions(db)[0][2:5] == (
            "accounts",
            "account_id",
            "id",
        )
        assert foreign_key_violations(db) == []
    finally:
        db.close()


def test_forward_migration_locks_history_and_applies_new_caliber(tmp_path):
    path = tmp_path / "forward.db"
    db = create_legacy_database(path)
    try:
        forward_migrate(db)

        columns = holding_columns(db)
        assert columns == ["id", "account_id", "qty", "rate", "locked_net", "net"]
        assert net_column_is_generated(db) is True
        assert [column.name for column in db.table(HOLDINGS_TABLE).columns] == [
            "id",
            "account_id",
            "qty",
            "rate",
            "locked_net",
        ]
        assert locked_history(db, 1) == 20
        assert get_meta(db, META_STATE) == STATE_V2
        assert json.loads(get_meta(db, META_LOCKED_IDS)) == [1]
        assert foreign_key_definitions(db)[0][2:5] == (
            "accounts",
            "account_id",
            "id",
        )
        assert foreign_key_violations(db) == []

        insert_new_era_row(db, row_id=2, qty=3, rate=10)
        assert stored_net_rows(db) == {1: 18.0, 2: 27.0}
        assert locked_history(db, 2) is None

        change_quantity(db, row_id=1, qty=4)
        assert stored_net_rows(db)[1] == 36.0
        assert locked_history(db, 1) == 20
        assert locked_history(db, 2) is None
    finally:
        db.close()


def test_failed_rollback_leaves_one_complete_usable_structure(tmp_path):
    path = tmp_path / "failure.db"
    db = _advance_to_v2_with_two_rows(path)
    try:
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint"):
            rollback_to_legacy(db, inject_write_failure=True)

        # The original connection is usable again after the atomic rollback.
        assert not db.conn.in_transaction
        assert stored_net_rows(db) == {1: 36.0, 2: 27.0}

        # An independent reader opening the file from disk sees the same
        # single, complete v2 structure.
        reader = open_database(path)
        try:
            assert reader.table_names().count(HOLDINGS_TABLE) == 1
            assert stray_migration_tables(reader) == []
            assert net_column_is_generated(reader) is True
            assert stored_net_rows(reader) == {1: 36.0, 2: 27.0}
            assert locked_history(reader, 1) == 20
            assert locked_history(reader, 2) is None
            assert foreign_key_definitions(reader)[0][2:5] == (
                "accounts",
                "account_id",
                "id",
            )
            assert foreign_key_violations(reader) == []
            assert get_meta(reader, META_STATE) == STATE_V2
        finally:
            reader.close()
    finally:
        db.close()


def test_successful_rollback_re_materializes_old_report_readings(tmp_path):
    path = tmp_path / "rollback.db"
    db = _advance_to_v2_with_two_rows(path)
    try:
        rollback_to_legacy(db)

        assert get_meta(db, META_STATE) == STATE_ROLLED_BACK
        assert holding_columns(db) == CANONICAL_ORDER
        rows = db.execute(
            f"SELECT id, qty, rate, net, locked_net, account_id "
            f"FROM {HOLDINGS_TABLE} ORDER BY id"
        ).fetchall()
        assert rows == [
            (1, 4.0, 10.0, 20.0, 20.0, 1),
            (2, 3.0, 10.0, 30.0, None, 1),
        ]
        assert old_report_rows(db) == {1: 20.0, 2: 30.0}
        assert foreign_key_definitions(db)[0][2:5] == (
            "accounts",
            "account_id",
            "id",
        )
        assert foreign_key_violations(db) == []
        linked = db.execute(
            "SELECT h.id, a.name FROM holdings h "
            "JOIN accounts a ON a.id = h.account_id ORDER BY h.id"
        ).fetchall()
        assert linked == [(1, "main-account"), (2, "main-account")]
    finally:
        db.close()

    # Durability check through a brand-new connection.
    reopened = open_database(path)
    try:
        assert old_report_rows(reopened) == {1: 20.0, 2: 30.0}
        assert locked_history(reopened, 1) == 20
        assert locked_history(reopened, 2) is None
        assert foreign_key_violations(reopened) == []
    finally:
        reopened.close()


def test_re_forward_repeated_execution_never_relocks_display_values(tmp_path):
    path = tmp_path / "reforward.db"
    db = _advance_to_v2_with_two_rows(path)
    try:
        rollback_to_legacy(db)
        rollback_to_legacy(db)  # rollback is itself idempotent
        assert old_report_rows(db) == {1: 20.0, 2: 30.0}

        forward_migrate(db)
        assert get_meta(db, META_STATE) == STATE_V2
        assert locked_history(db, 1) == 20
        assert locked_history(db, 2) is None
        assert stored_net_rows(db) == {1: 36.0, 2: 27.0}
        assert json.loads(get_meta(db, META_LOCKED_IDS)) == [1]

        # Repeating the forward switch must keep the same locks and readings.
        forward_migrate(db)
        forward_migrate(db)
        assert locked_history(db, 1) == 20
        assert locked_history(db, 2) is None
        assert stored_net_rows(db) == {1: 36.0, 2: 27.0}
        assert net_column_is_generated(db) is True
        assert stray_migration_tables(db) == []
        assert foreign_key_violations(db) == []
        assert set(holding_columns(db)) == set(CANONICAL_ORDER)
    finally:
        db.close()


def test_forward_twice_without_rollback_is_stable(tmp_path):
    path = tmp_path / "stable.db"
    db = create_legacy_database(path)
    try:
        forward_migrate(db)
        insert_new_era_row(db, row_id=2, qty=3, rate=10)
        forward_migrate(db)
        forward_migrate(db)
        assert locked_history(db, 1) == 20
        assert locked_history(db, 2) is None
        assert stored_net_rows(db) == {1: 18.0, 2: 27.0}
        assert net_column_is_generated(db) is True
    finally:
        db.close()


def test_run_scenario_end_to_end_collects_all_checks(tmp_path):
    path = tmp_path / "scenario.db"
    checks = run_scenario(path, echo=False)
    assert len(checks) == 49
    assert all(ok for _, ok, _ in checks), [
        (label, detail) for label, ok, detail in checks if not ok
    ]
    assert path.exists()


def test_solution_cli_entry_point(tmp_path):
    db_path = tmp_path / "cli.db"
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "solution.py"), "--db", str(db_path)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert "49/49 checks passed" in result.stdout
    assert db_path.exists()
