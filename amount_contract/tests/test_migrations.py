from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import sqlalchemy as sa

from amount_contract.cli import (
    ROOT,
    run_large,
    run_seed,
)
from amount_contract.contract import Disposition


def sqlite_path(tmp_path: Path) -> Path:
    return tmp_path / "acceptance.sqlite"


def test_seeded_acceptance_end_to_end(tmp_path):
    result = run_seed(sqlite_path(tmp_path))
    old = result["old_ingest"]
    new = result["new_ingest"]
    assert old["accepted"] == 7
    assert old["review"] == 4
    assert old["rejected"] == 2
    assert new["accepted"] == 1
    assert new["rejected"] == 6
    assert result["corrections"]["accepted"]["disposition"] == "accepted"
    assert result["corrections"]["currency_violation"]["disposition"] == "rejected"
    assert result["corrections"]["null_superseded"]["whole_row_violations"] == [
        "ck_amount_contract_superseded_pair"
    ]
    assert result["corrections"]["noop"]["reason"] == "noop_correction"
    assert result["corrections"]["stale"]["reason"] == "stale_expected_version"
    assert result["mixed_epoch_supplement"]["disposition"] == "accepted"
    assert result["mixed_row"]["amount_minor"] == 20_000
    assert result["mixed_row"]["source_row_version"] == 2
    assert result["agreeing_supplement"]["disposition"] == "accepted"
    assert result["agreeing_supplement"]["reason"] == "supplement_agrees"
    assert result["conflicting_supplement"]["disposition"] == "review"
    assert result["conflicting_supplement"]["reason"] == "mixed_epoch_conflict"
    assert result["sibling_row"]["amount_minor"] == 10_000
    assert result["corrected_row"]["amount_minor"] == 10_100
    assert result["corrected_row"]["superseded_amount_minor"] == 10_000
    assert result["new_epoch_row"]["amount_minor"] == 90_000
    assert result["downgrade"]["contract_present"] is False
    assert result["downgrade"]["archived_signed_value"] is not None
    archived = json.loads(result["downgrade"]["archived_signed_value"]["row_json"])
    assert archived["amount_minor"] == "10000"
    history = result["history"]
    assert history["signed_original"]["amount_minor"] == 10_000
    assert history["contract"]["amount_minor"] == 10_100


def test_large_selective_revalidation(tmp_path):
    result = run_large(
        tmp_path / "large.sqlite", limit=100_000, corrections=317, seed=20261209
    )
    assert result["full_import"]["rows_read"] == 100_000
    assert result["local_revalidation"]["source_rows_read"] == 317
    assert result["local_revalidation"]["contract_rows_read"] == 317
    assert result["local_revalidation"]["rows_read"] == 634
    assert result["local_revalidation"]["below_one_fifth"] is True
    assert result["corrections"]["rejected"] == 159
    assert result["corrections"]["accepted"] == 158
    assert result["corrections"]["rejected_do_not_change_neighbours"] is True
    assert result["corrections"]["rejected_neighbours_unchanged"] is True
    assert result["corrections"]["target_rows_read"] == 0
    assert result["signed_history"]["signed_original"]["amount_minor"] > 0


def test_large_is_deterministic(tmp_path):
    first = run_large(tmp_path / "a.sqlite", limit=20_000, corrections=101, seed=7)
    second = run_large(tmp_path / "b.sqlite", limit=20_000, corrections=101, seed=7)
    assert first["checksum"] == second["checksum"]
    assert first["corrections"]["accepted"] == second["corrections"]["accepted"]
    assert first["corrections"]["rejected"] == second["corrections"]["rejected"]


def test_reimport_does_not_regress_a_signed_correction(tmp_path):
    from amount_contract.cli import make_engine, populate, submit_correction
    from amount_contract.contract import LEGACY_ROW_VERSION
    from amount_contract.ingest import (
        ingest_staging,
        read_contract,
        read_source_backup,
    )

    url = f"sqlite:///{tmp_path / 'reimport.sqlite'}"
    populate(url)
    engine = make_engine(url)
    with engine.begin() as conn:
        ingest_staging(conn, generation="old", run_id="before-correction")
        before = read_contract(conn, "legacy-to-correct")
        assert before["row_version"] == LEGACY_ROW_VERSION
        accepted = submit_correction(
            conn,
            correction_id="reimport-c1",
            message_id="legacy-to-correct",
            expected_row_version=LEGACY_ROW_VERSION,
            payload={"amount_minor": 10_100},
        )
        assert accepted.reason == "corrected"
        after_correction = read_contract(conn, "legacy-to-correct")
        assert after_correction["amount_minor"] == 10_100
        assert after_correction["row_version"] == 2
        reimported = ingest_staging(
            conn,
            generation="old",
            message_ids=["legacy-to-correct"],
            source_rows=13,
            run_id="reimport",
        )
        assert reimported.review == 1
        after_reimport = read_contract(conn, "legacy-to-correct")
        assert after_reimport["amount_minor"] == 10_100
        assert after_reimport["row_version"] == 2
        decision = conn.execute(
            sa.text(
                "SELECT disposition, reason FROM decision_log "
                "WHERE message_id = 'legacy-to-correct' "
                "ORDER BY decision_id DESC LIMIT 1"
            )
        ).mappings().first()
        assert decision["disposition"] == "review"
        assert decision["reason"] == "corrected_row_conflict"
        archive = read_source_backup(conn, "legacy-to-correct")
        assert archive is not None


def test_rebuild_from_revision_one_with_existing_rows(tmp_path):
    from alembic import command
    from amount_contract.cli import alembic_config, sqlite_url

    path = tmp_path / "rebuild.sqlite"
    url = sqlite_url(path)
    command.upgrade(alembic_config(url), "0001_legacy_warehouse")
    engine = sa.create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO source_message_old (message_id, amount_minor, "
                "amount_text, currency, row_version, amount_origin, "
                "native_amount, native_currency, native_credential, "
                "amount_carriers, currency_present, row_version_present, "
                "native_carriers) VALUES ('keep', '12345', NULL, 'CNY', 1, "
                "'native', '123.45', 'CNY', 'receipt', 'minor', 1, 1, "
                "'origin,value,unit,evidence')"
            )
        )
    command.upgrade(alembic_config(url), "head")
    with engine.connect() as conn:
        row = conn.execute(
            sa.text(
                "SELECT amount_minor, currency_code, row_version, settled_on "
                "FROM amount_contract WHERE message_id = 'keep'"
            )
        ).mappings().first()
        assert row is not None
        assert row["amount_minor"] == 12_345
        assert row["currency_code"] == "CNY"
        assert row["row_version"] == 1
        assert row["settled_on"] is None
    command.downgrade(alembic_config(url), "0001_legacy_warehouse")
    with engine.connect() as conn:
        assert "amount_contract" not in sa.inspect(conn).get_table_names()
    command.upgrade(alembic_config(url), "head")
    with engine.connect() as conn:
        row = conn.execute(
            sa.text(
                "SELECT amount_minor FROM amount_contract WHERE message_id = 'keep'"
            )
        ).mappings().first()
        assert row is not None and row["amount_minor"] == 12_345


def test_sqlite_contract_checks_survive_batch_rebuild(tmp_path):
    from amount_contract.cli import populate

    path = tmp_path / "checks.sqlite"
    populate(f"sqlite:///{path}")
    engine = sa.create_engine(f"sqlite:///{path}")
    with engine.connect() as conn:
        ddl = conn.execute(
            sa.text(
                "SELECT sql FROM sqlite_master WHERE type='table' "
                "AND name='amount_contract'"
            )
        ).scalar()
        assert ddl is not None
        assert ddl.count("CONSTRAINT ck_amount_contract") == 7
        assert "settled_on DATE" in ddl
        for name in (
            "ck_amount_contract_nonnegative",
            "ck_amount_contract_envelope",
            "ck_amount_contract_currency",
            "ck_amount_contract_superseded_pair",
            "ck_amount_contract_superseded_nonnegative",
            "ck_amount_contract_superseded_currency",
            "ck_amount_contract_row_version",
        ):
            assert name in ddl
    with engine.begin() as conn:
        with pytest.raises(sa.exc.IntegrityError):
            conn.execute(
                sa.text(
                    "INSERT INTO amount_contract (message_id, amount_minor, "
                    "currency_code, row_version, source_row_version) VALUES "
                    "('bad', 100, 'USD', 1, 1)"
                )
            )
    with engine.begin() as conn:
        with pytest.raises(sa.exc.IntegrityError):
            conn.execute(
                sa.text(
                    "INSERT INTO amount_contract (message_id, amount_minor, "
                    "currency_code, row_version, source_row_version) VALUES "
                    "('bad2', 100, 'CNY', 2, 1)"
                )
            )


def test_postgresql_offline_generation_has_no_live_connection(tmp_path):
    env = dict(os.environ)
    env["AMOUNT_CONTRACT_URL"] = "postgresql://u:p@localhost:1/definitely_absent"
    cfg = ROOT / "alembic.ini"
    upgrade = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(cfg), "upgrade", "head", "--sql"],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
    )
    assert upgrade.returncode == 0, upgrade.stderr
    assert "CREATE TABLE amount_contract" in upgrade.stdout
    assert "ADD COLUMN settled_on DATE" in upgrade.stdout
    assert "BEGIN;" in upgrade.stdout
    downgrade = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            str(cfg),
            "downgrade",
            "head:0001_legacy_warehouse",
            "--sql",
        ],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
    )
    assert downgrade.returncode == 0, downgrade.stderr
    assert "DROP TABLE amount_contract" in downgrade.stdout
    assert "DROP COLUMN settled_on" in downgrade.stdout
