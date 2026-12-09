"""Promote declarations into the settled amount contract.

Revision ID: 0002_amount_contract
Revises: 0001_legacy_warehouse
Create Date: 2026-12-09
"""
from __future__ import annotations

import datetime
from typing import Any, Sequence, Union

from alembic import op
import sqlalchemy as sa

from amount_contract.contract import (
    Disposition,
    evaluate_source,
    source_mapping_from_staging,
)

revision: str = "0002_amount_contract"
down_revision: Union[str, None] = "0001_legacy_warehouse"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _contract_columns() -> list[sa.Column[Any]]:
    return [
        sa.Column("message_id", sa.String(64), primary_key=True),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency_code", sa.String(3), nullable=False),
        sa.Column("row_version", sa.Integer(), nullable=False),
        sa.Column("source_row_version", sa.Integer(), nullable=False),
        sa.Column("superseded_amount_minor", sa.BigInteger(), nullable=True),
        sa.Column("superseded_currency", sa.String(3), nullable=True),
    ]


def _contract_constraints() -> list[sa.Constraint]:
    return [
        sa.CheckConstraint(
            "row_version >= 1", name="ck_amount_contract_row_version"
        ),
        sa.CheckConstraint(
            "amount_minor >= 0", name="ck_amount_contract_nonnegative"
        ),
        sa.CheckConstraint(
            "amount_minor < 1000000000000",
            name="ck_amount_contract_envelope",
        ),
        sa.CheckConstraint(
            "currency_code = 'CNY'", name="ck_amount_contract_currency"
        ),
        sa.CheckConstraint(
            "row_version = 1 OR (superseded_amount_minor IS NOT NULL "
            "AND superseded_currency IS NOT NULL)",
            name="ck_amount_contract_superseded_pair",
        ),
        sa.CheckConstraint(
            "superseded_amount_minor IS NULL OR superseded_amount_minor >= 0",
            name="ck_amount_contract_superseded_nonnegative",
        ),
        sa.CheckConstraint(
            "superseded_currency IS NULL OR superseded_currency = 'CNY'",
            name="ck_amount_contract_superseded_currency",
        ),
    ]


def _record_decision(
    bind: sa.Connection,
    *,
    message_id: str,
    disposition: str,
    reason: str,
    detail: str,
) -> None:
    bind.execute(
        sa.text(
            "INSERT INTO decision_log "
            "(correction_id, message_id, disposition, reason, detail, "
            "recorded_at) VALUES (NULL, :message_id, :disposition, :reason, "
            ":detail, :recorded_at)"
        ),
        {
            "message_id": message_id,
            "disposition": disposition,
            "reason": reason,
            "detail": detail,
            "recorded_at": datetime.datetime.now(datetime.UTC).replace(
                tzinfo=None
            ),
        },
    )


def _backfill_legacy_contract(bind: sa.Connection) -> None:
    """Apply the amount contract to every legacy row, exactly and visibly."""

    rows = bind.execute(sa.text("SELECT * FROM source_message_old")).mappings()
    existing = {
        row[0]
        for row in bind.execute(
            sa.text("SELECT message_id FROM amount_contract")
        )
    }
    for row in rows:
        raw = dict(row)
        message_id = str(raw["message_id"])
        evaluation = evaluate_source(
            source_mapping_from_staging(raw, generation="old"),
            transport_generation="old",
        )
        if evaluation.accepted and message_id not in existing:
            item = evaluation.row
            bind.execute(
                sa.text(
                    "INSERT INTO amount_contract "
                    "(message_id, amount_minor, currency_code, row_version, "
                    "source_row_version, superseded_amount_minor, "
                    "superseded_currency) VALUES "
                    "(:message_id, :amount_minor, :currency_code, "
                    ":row_version, :source_row_version, "
                    ":superseded_amount_minor, :superseded_currency)"
                ),
                item,
            )
            existing.add(message_id)
        elif not evaluation.accepted:
            _record_decision(
                bind,
                message_id=message_id,
                disposition=evaluation.disposition.value,
                reason=evaluation.reason,
                detail=evaluation.detail,
            )


def upgrade() -> None:
    op.create_table(
        "source_message_new",
        sa.Column("message_id", sa.String(64), primary_key=True),
        sa.Column("amount_minor", sa.String(64), nullable=True),
        sa.Column("amount_decimal", sa.Text(), nullable=True),
        sa.Column("currency_code", sa.String(3), nullable=True),
        sa.Column("row_version", sa.Integer(), nullable=True),
        sa.Column("native_value", sa.Text(), nullable=True),
        sa.Column("native_unit", sa.String(3), nullable=True),
        sa.Column("native_evidence", sa.Text(), nullable=True),
        sa.Column(
            "amount_carriers", sa.Text(), nullable=False, server_default=sa.text("''")
        ),
        sa.Column(
            "currency_present",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "row_version_present",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "native_carriers", sa.Text(), nullable=False, server_default=sa.text("''")
        ),
        sa.CheckConstraint(
            "amount_carriers IN ('', 'minor', 'decimal', 'minor,decimal')",
            name="ck_source_message_new_amount_carriers",
        ),
    )
    op.create_table("amount_contract", *_contract_columns(), *_contract_constraints())
    op.create_table(
        "correction_backup",
        sa.Column("correction_id", sa.String(64), primary_key=True),
        sa.Column("message_id", sa.String(64), nullable=False),
        sa.Column("expected_row_version", sa.Integer(), nullable=False),
        sa.Column("patch_json", sa.Text(), nullable=False),
        sa.Column("operator", sa.String(64), nullable=False),
        sa.Column("received_at", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "declaration_control",
        sa.Column("message_id", sa.String(64), primary_key=True),
        sa.Column("amount_carriers", sa.Text(), nullable=False),
        sa.Column("currency_present", sa.Integer(), nullable=False),
        sa.Column("row_version_present", sa.Integer(), nullable=False),
        sa.Column("native_carriers", sa.Text(), nullable=False),
    )

    bind = op.get_bind()
    if not op.get_context().as_sql:
        _backfill_legacy_contract(bind)
        bind.execute(
            sa.text(
                "INSERT INTO correction_backup "
                "(correction_id, message_id, expected_row_version, patch_json, "
                "operator, received_at) "
                "SELECT correction_id, message_id, expected_row_version, "
                "patch_json, operator, received_at FROM correction_inbox"
            )
        )
        bind.execute(
            sa.text(
                "INSERT INTO declaration_control "
                "(message_id, amount_carriers, currency_present, "
                "row_version_present, native_carriers) "
                "SELECT message_id, amount_carriers, currency_present, "
                "row_version_present, native_carriers FROM source_message_old"
            )
        )
        backfill_source_backup(bind)

    if op.get_context().dialect.name == "sqlite":
        with op.batch_alter_table(
            "amount_contract", recreate="always"
        ) as batch_op:
            batch_op.add_column(sa.Column("settled_on", sa.Date(), nullable=True))
    else:
        op.add_column(
            "amount_contract",
            sa.Column("settled_on", sa.Date(), nullable=True),
        )


def backfill_source_backup(bind: sa.Connection) -> None:
    """Keep the signed legacy values queryable after a downgrade."""

    rows = bind.execute(sa.text("SELECT * FROM source_message_old")).mappings()
    for row in rows:
        raw = dict(row)
        bind.execute(
            sa.text(
                "INSERT INTO source_backup "
                "(backup_generation, message_id, row_json, amount_carriers, "
                "currency_present, row_version_present, native_carriers) "
                "VALUES ('legacy', :message_id, :row_json, :amount_carriers, "
                ":currency_present, :row_version_present, :native_carriers) "
                "ON CONFLICT (backup_generation, message_id) DO NOTHING"
            ),
            {
                "message_id": raw["message_id"],
                "row_json": _json(raw),
                "amount_carriers": raw["amount_carriers"],
                "currency_present": raw["currency_present"],
                "row_version_present": raw["row_version_present"],
                "native_carriers": raw["native_carriers"],
            },
        )


def _json(raw: dict[str, Any]) -> str:
    import json

    return json.dumps(raw, sort_keys=True, default=str)


def downgrade() -> None:
    if op.get_context().dialect.name == "sqlite":
        with op.batch_alter_table(
            "amount_contract", recreate="always"
        ) as batch_op:
            batch_op.drop_column("settled_on")
    else:
        op.drop_column("amount_contract", "settled_on")
    op.drop_table("declaration_control")
    op.drop_table("correction_backup")
    op.drop_table("amount_contract")
    op.drop_table("source_message_new")
