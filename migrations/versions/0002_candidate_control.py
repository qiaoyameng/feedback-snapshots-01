# mypy: allow-untyped-defs, allow-incomplete-defs, allow-untyped-calls
# mypy: no-warn-return-any, allow-any-generics

"""Candidate / acceptance control plane (revision 0002).

Extends the legacy control tables in place and adds the part, manifest,
revision-ledger and signed-query tables.  The downgrade restores exactly
the revision 0001 shape; SQLite column removals use Alembic batch mode.
SQLite has no ``ALTER TABLE ADD CONSTRAINT``, so unique keys are added as
unique indexes.
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

_ADDED_BATCH_COLUMNS = (
    ("batch_tag", sa.String(length=128)),
    ("accepted_revision", sa.String(length=32)),
    ("accepted_at", sa.Float()),
    ("accepted_json", sa.Text()),
    ("published_at", sa.Float()),
    ("published_seq", sa.Integer()),
)

_ADDED_VOLUME_COLUMNS = (
    ("warehouse", sa.String(length=64)),
    ("expected_rows", sa.Integer()),
    ("manifest_rows", sa.Integer()),
    ("content_rows", sa.Integer()),
    ("source_revision", sa.String(length=64)),
    ("manifest_path", sa.Text()),
    ("manifest_signature", sa.Text()),
    ("content_digest", sa.String(length=64)),
    ("ingested_under_revision", sa.String(length=32)),
    ("verified_at", sa.Float()),
)


def upgrade() -> None:
    for name, type_ in _ADDED_BATCH_COLUMNS:
        op.add_column("batches", sa.Column(name, type_, nullable=True))
    for name, type_ in _ADDED_VOLUME_COLUMNS:
        op.add_column("volumes", sa.Column(name, type_, nullable=True))

    op.drop_index("ix_volumes_batch_source", table_name="volumes")
    op.create_index(
        "ix_batches_tag_unique", "batches", ["tag"], unique=True
    )
    op.create_index(
        "ix_volumes_batch_source_volume",
        "volumes",
        ["batch_id", "source", "volume"],
        unique=True,
    )

    op.create_table(
        "volume_parts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("volume_id", sa.Integer(), nullable=False),
        sa.Column("part_name", sa.String(length=128), nullable=False),
        sa.Column("lane", sa.String(length=32), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("start_row", sa.Integer(), nullable=False),
        sa.Column("signed_rows", sa.Integer(), nullable=False),
        sa.Column("stored_rows", sa.Integer(), nullable=False),
        sa.Column("owned_from", sa.Integer(), nullable=False),
        sa.Column("owned_to", sa.Integer(), nullable=False),
        sa.Column("contribution_digest", sa.String(length=64), nullable=False),
        sa.Column("verified", sa.Integer(), nullable=False),
        sa.Column("file_digest", sa.String(length=64), nullable=False),
        sa.UniqueConstraint(
            "volume_id", "part_name", name="uq_volume_parts_part"
        ),
    )
    op.create_index(
        "ix_volume_parts_stream",
        "volume_parts",
        ["volume_id", "part_name"],
    )
    op.create_table(
        "source_manifests",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("batch_id", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("volume", sa.Integer(), nullable=False),
        sa.Column("manifest_path", sa.Text(), nullable=False),
        sa.Column("signature", sa.Text(), nullable=False),
        sa.Column("source_revision", sa.String(length=64), nullable=False),
        sa.Column("rows", sa.Integer(), nullable=False),
        sa.Column("parts_json", sa.Text(), nullable=False),
        sa.Column("adopted_at", sa.Float()),
        sa.UniqueConstraint(
            "batch_id",
            "source",
            "volume",
            name="uq_source_manifests_volume",
        ),
    )
    op.create_table(
        "batch_manifests",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("batch_id", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("signature", sa.Text(), nullable=False),
        sa.Column("source_revision", sa.String(length=64), nullable=False),
        sa.Column("revision_seq", sa.Integer(), nullable=False),
        sa.UniqueConstraint(
            "batch_id", "source", name="uq_batch_manifests_source"
        ),
    )
    op.create_table(
        "source_revision_ledger",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("revision_id", sa.String(length=64), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("effective_revision", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
    )
    op.create_index(
        "ix_source_revision_ledger_source",
        "source_revision_ledger",
        ["source", "revision_id", "revision"],
    )
    op.create_table(
        "published_queries",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("batch_id", sa.Integer(), nullable=False),
        sa.Column("batch_tag", sa.String(length=128), nullable=False),
        sa.Column("record_json", sa.Text(), nullable=False),
        sa.Column("signature", sa.Text(), nullable=False),
        sa.Column("issued_at", sa.Float(), nullable=False),
        sa.Column("created_seq", sa.Integer(), nullable=False),
    )
    op.create_index(
        "ix_published_queries_seq",
        "published_queries",
        ["created_seq"],
    )


def downgrade() -> None:
    op.drop_index("ix_published_queries_seq", table_name="published_queries")
    op.drop_table("published_queries")
    op.drop_index(
        "ix_source_revision_ledger_source",
        table_name="source_revision_ledger",
    )
    op.drop_table("source_revision_ledger")
    op.drop_table("batch_manifests")
    op.drop_table("source_manifests")
    op.drop_index("ix_volume_parts_stream", table_name="volume_parts")
    op.drop_table("volume_parts")

    with op.batch_alter_table("volumes") as batch_op:
        for name, _type in reversed(_ADDED_VOLUME_COLUMNS):
            batch_op.drop_column(name)
    with op.batch_alter_table("batches") as batch_op:
        for name, _type in reversed(_ADDED_BATCH_COLUMNS):
            batch_op.drop_column(name)

    op.drop_index("ix_volumes_batch_source_volume", table_name="volumes")
    op.drop_index("ix_batches_tag_unique", table_name="batches")
    op.create_index(
        "ix_volumes_batch_source", "volumes", ["batch_id", "source", "volume"]
    )
