"""Add lossless legacy staging and correction audit shapes.

Revision ID: 0001_legacy_warehouse
Revises:
Create Date: 2026-12-09
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0001_legacy_warehouse"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "source_message_old",
        sa.Column("message_id", sa.String(64), primary_key=True),
        sa.Column("amount_minor", sa.String(64), nullable=True),
        sa.Column("amount_text", sa.Text(), nullable=True),
        sa.Column("currency", sa.String(3), nullable=True),
        sa.Column("row_version", sa.Integer(), nullable=True),
        sa.Column("amount_origin", sa.String(16), nullable=True),
        sa.Column("native_amount", sa.Text(), nullable=True),
        sa.Column("native_currency", sa.String(3), nullable=True),
        sa.Column("native_credential", sa.Text(), nullable=True),
        sa.Column("amount_carriers", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("currency_present", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("row_version_present", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("native_carriers", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.CheckConstraint(
            "amount_carriers IN ('', 'minor', 'decimal', 'minor,decimal')",
            name="ck_source_message_old_amount_carriers",
        ),
        sa.CheckConstraint(
            "native_carriers IN ('', 'origin', 'value', 'unit', 'evidence', "
            "'origin,value', 'origin,unit', 'origin,evidence', "
            "'value,unit', 'value,evidence', 'unit,evidence', "
            "'origin,value,unit', 'origin,value,evidence', "
            "'origin,unit,evidence', 'value,unit,evidence', "
            "'origin,value,unit,evidence')",
            name="ck_source_message_old_native_carriers",
        ),
    )
    op.create_table(
        "correction_inbox",
        sa.Column("correction_id", sa.String(64), primary_key=True),
        sa.Column("message_id", sa.String(64), nullable=False),
        sa.Column("expected_row_version", sa.Integer(), nullable=False),
        sa.Column("patch_json", sa.Text(), nullable=False),
        sa.Column("operator", sa.String(64), nullable=False),
        sa.Column("received_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "correction_id", name="uq_correction_inbox_correction_id"
        ),
    )
    op.create_table(
        "decision_log",
        sa.Column(
            "decision_id", sa.Integer(), primary_key=True, autoincrement=True
        ),
        sa.Column("correction_id", sa.String(64), nullable=True),
        sa.Column("message_id", sa.String(64), nullable=False),
        sa.Column("disposition", sa.String(16), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.Column("recorded_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "disposition IN ('accepted', 'review', 'rejected')",
            name="ck_decision_log_disposition",
        ),
    )
    op.create_table(
        "correction_audit",
        sa.Column(
            "audit_id", sa.Integer(), primary_key=True, autoincrement=True
        ),
        sa.Column("correction_id", sa.String(64), nullable=False),
        sa.Column("message_id", sa.String(64), nullable=False),
        sa.Column("previous_row_version", sa.Integer(), nullable=False),
        sa.Column("previous_amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("previous_currency_code", sa.String(3), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency_code", sa.String(3), nullable=False),
        sa.Column("operator", sa.String(64), nullable=False),
        sa.Column("recorded_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["correction_id"],
            ["correction_inbox.correction_id"],
            name="fk_correction_audit_correction_id",
        ),
    )
    op.create_table(
        "staging_run",
        sa.Column("run_id", sa.String(64), primary_key=True),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("source_rows", sa.Integer(), nullable=False),
        sa.Column("rows_read", sa.Integer(), nullable=False),
        sa.Column("accepted", sa.Integer(), nullable=False),
        sa.Column("review", sa.Integer(), nullable=False),
        sa.Column("rejected", sa.Integer(), nullable=False),
        sa.Column("details_json", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "rows_read >= 0", name="ck_staging_run_rows_read_nonnegative"
        ),
        sa.CheckConstraint(
            "source_rows >= 0", name="ck_staging_run_source_rows_nonnegative"
        ),
        sa.CheckConstraint(
            "accepted + review + rejected >= 0",
            name="ck_staging_run_dispositions",
        ),
    )
    op.create_table(
        "source_backup",
        sa.Column("backup_generation", sa.String(8), nullable=False),
        sa.Column("message_id", sa.String(64), nullable=False),
        sa.Column("row_json", sa.Text(), nullable=False),
        sa.Column("amount_carriers", sa.Text(), nullable=False),
        sa.Column("currency_present", sa.Integer(), nullable=False),
        sa.Column("row_version_present", sa.Integer(), nullable=False),
        sa.Column("native_carriers", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint(
            "backup_generation",
            "message_id",
            name="pk_source_backup",
        ),
        sa.CheckConstraint(
            "backup_generation IN ('legacy', 'current')",
            name="ck_source_backup_generation",
        ),
    )


def downgrade() -> None:
    op.drop_table("source_backup")
    op.drop_table("staging_run")
    op.drop_table("correction_audit")
    op.drop_table("decision_log")
    op.drop_table("correction_inbox")
    op.drop_table("source_message_old")
