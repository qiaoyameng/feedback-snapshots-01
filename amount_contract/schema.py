"""Declarative SQLAlchemy tables for the acceptance harness.

They mirror the two migration revisions.  Tables that only exist after the
second epoch are created lazily by the harness, never by the test schema
helper, so the Alembic migrations remain the sole schema authority.
"""

from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
)

from amount_contract.contract import CURRENT_ROW_VERSION, LEGACY_ROW_VERSION

metadata = MetaData()

source_message_old = Table(
    "source_message_old",
    metadata,
    Column("message_id", String(64), primary_key=True),
    Column("amount_minor", String(64)),
    Column("amount_text", Text),
    Column("currency", String(3)),
    Column("row_version", Integer),
    Column("amount_origin", String(16)),
    Column("native_amount", Text),
    Column("native_currency", String(3)),
    Column("native_credential", Text),
    Column("amount_carriers", Text, nullable=False, server_default=""),
    Column("currency_present", Integer, nullable=False, server_default="0"),
    Column("row_version_present", Integer, nullable=False, server_default="0"),
    Column("native_carriers", Text, nullable=False, server_default=""),
)

source_message_new = Table(
    "source_message_new",
    metadata,
    Column("message_id", String(64), primary_key=True),
    Column("amount_minor", String(64)),
    Column("amount_decimal", Text),
    Column("currency_code", String(3)),
    Column("row_version", Integer),
    Column("native_value", Text),
    Column("native_unit", String(3)),
    Column("native_evidence", Text),
    Column("amount_carriers", Text, nullable=False, server_default=""),
    Column("currency_present", Integer, nullable=False, server_default="0"),
    Column("row_version_present", Integer, nullable=False, server_default="0"),
    Column("native_carriers", Text, nullable=False, server_default=""),
    CheckConstraint(
        "amount_carriers IN ('', 'minor', 'decimal', 'minor,decimal')",
        name="ck_source_message_new_amount_carriers",
    ),
)

amount_contract = Table(
    "amount_contract",
    metadata,
    Column("message_id", String(64), primary_key=True),
    Column("amount_minor", BigInteger, nullable=False),
    Column("currency_code", String(3), nullable=False),
    Column("row_version", Integer, nullable=False),
    Column("source_row_version", Integer, nullable=False),
    Column("superseded_amount_minor", BigInteger),
    Column("superseded_currency", String(3)),
    Column("settled_on", Date()),
)

correction_inbox = Table(
    "correction_inbox",
    metadata,
    Column("correction_id", String(64), primary_key=True),
    Column("message_id", String(64), nullable=False),
    Column("expected_row_version", Integer, nullable=False),
    Column("patch_json", Text, nullable=False),
    Column("operator", String(64), nullable=False),
    Column("received_at", DateTime, nullable=False),
    UniqueConstraint(
        "correction_id", name="uq_correction_inbox_correction_id"
    ),
)

decision_log = Table(
    "decision_log",
    metadata,
    Column("decision_id", Integer, primary_key=True, autoincrement=True),
    Column("correction_id", String(64)),
    Column("message_id", String(64), nullable=False),
    Column("disposition", String(16), nullable=False),
    Column("reason", Text, nullable=False),
    Column("detail", Text, nullable=False),
    Column("recorded_at", DateTime, nullable=False),
)

correction_audit = Table(
    "correction_audit",
    metadata,
    Column("audit_id", Integer, primary_key=True, autoincrement=True),
    Column(
        "correction_id",
        String(64),
        ForeignKey(
            "correction_inbox.correction_id",
            name="fk_correction_audit_correction_id",
        ),
        nullable=False,
    ),
    Column("message_id", String(64), nullable=False),
    Column("previous_row_version", Integer, nullable=False),
    Column("previous_amount_minor", BigInteger, nullable=False),
    Column("previous_currency_code", String(3), nullable=False),
    Column("amount_minor", BigInteger, nullable=False),
    Column("currency_code", String(3), nullable=False),
    Column("operator", String(64), nullable=False),
    Column("recorded_at", DateTime, nullable=False),
)

correction_backup = Table(
    "correction_backup",
    metadata,
    Column("correction_id", String(64), primary_key=True),
    Column("message_id", String(64), nullable=False),
    Column("expected_row_version", Integer, nullable=False),
    Column("patch_json", Text, nullable=False),
    Column("operator", String(64), nullable=False),
    Column("received_at", DateTime, nullable=False),
)

declaration_control = Table(
    "declaration_control",
    metadata,
    Column("message_id", String(64), primary_key=True),
    Column("amount_carriers", Text, nullable=False),
    Column("currency_present", Integer, nullable=False),
    Column("row_version_present", Integer, nullable=False),
    Column("native_carriers", Text, nullable=False),
)

source_backup = Table(
    "source_backup",
    metadata,
    Column("backup_generation", String(8), primary_key=True),
    Column("message_id", String(64), primary_key=True),
    Column("row_json", Text, nullable=False),
    Column("amount_carriers", Text, nullable=False),
    Column("currency_present", Integer, nullable=False),
    Column("row_version_present", Integer, nullable=False),
    Column("native_carriers", Text, nullable=False),
)

staging_run = Table(
    "staging_run",
    metadata,
    Column("run_id", String(64), primary_key=True),
    Column("started_at", DateTime, nullable=False),
    Column("finished_at", DateTime),
    Column("source_rows", Integer, nullable=False),
    Column("rows_read", Integer, nullable=False),
    Column("accepted", Integer, nullable=False),
    Column("review", Integer, nullable=False),
    Column("rejected", Integer, nullable=False),
    Column("details_json", Text, nullable=False),
)

__all__ = [
    "CURRENT_ROW_VERSION",
    "LEGACY_ROW_VERSION",
    "amount_contract",
    "correction_audit",
    "correction_backup",
    "correction_inbox",
    "declaration_control",
    "decision_log",
    "metadata",
    "source_backup",
    "source_message_new",
    "source_message_old",
    "staging_run",
]
