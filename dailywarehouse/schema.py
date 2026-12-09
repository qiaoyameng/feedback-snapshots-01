# mypy: allow-untyped-defs, allow-incomplete-defs, allow-untyped-calls
# mypy: no-warn-return-any, allow-any-generics

"""SQLAlchemy Core metadata for the control plane.

The migrations in ``migrations/versions`` are the source of truth; this
metadata mirrors the head revision so Alembic can compare against it.
SQLite has no ``ALTER TABLE ADD CONSTRAINT``, so table-scoped uniqueness
on the legacy tables is expressed as unique indexes.
"""

from __future__ import annotations

from sqlalchemy import Column
from sqlalchemy import Float
from sqlalchemy import Index
from sqlalchemy import Integer
from sqlalchemy import MetaData
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import Text
from sqlalchemy import UniqueConstraint

metadata = MetaData()


batches = Table(
    "batches",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("stage", String(32), nullable=False),
    Column("tag", String(128), nullable=False),
    Column("batch_tag", String(128)),
    Column("accepted_revision", String(32)),
    Column("accepted_at", Float),
    Column("accepted_json", Text),
    Column("published_at", Float),
    Column("published_seq", Integer),
)

volumes = Table(
    "volumes",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("batch_id", Integer, nullable=False),
    Column("source", String(64), nullable=False),
    Column("volume", Integer, nullable=False),
    Column("warehouse", String(64), nullable=False),
    Column("expected_rows", Integer, nullable=False),
    Column("manifest_rows", Integer, nullable=False),
    Column("content_rows", Integer, nullable=False),
    Column("source_revision", String(64), nullable=False),
    Column("manifest_path", Text, nullable=False),
    Column("manifest_signature", Text, nullable=False),
    Column("content_digest", String(64), nullable=False),
    Column("ingested_under_revision", String(32), nullable=False),
    Column("verified_at", Float),
)

volume_rows = Table(
    "volume_rows",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("volume_id", Integer, nullable=False),
    Column("seq", Integer, nullable=False),
    Column("payload", Text, nullable=False),
)

volume_parts = Table(
    "volume_parts",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("volume_id", Integer, nullable=False),
    Column("part_name", String(128), nullable=False),
    Column("lane", String(32), nullable=False),
    Column("path", Text, nullable=False),
    Column("start_row", Integer, nullable=False),
    Column("signed_rows", Integer, nullable=False),
    Column("stored_rows", Integer, nullable=False),
    Column("owned_from", Integer, nullable=False),
    Column("owned_to", Integer, nullable=False),
    Column("contribution_digest", String(64), nullable=False),
    Column("verified", Integer, nullable=False),
    Column("file_digest", String(64), nullable=False),
    UniqueConstraint("volume_id", "part_name", name="uq_volume_parts_part"),
)

source_manifests = Table(
    "source_manifests",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("batch_id", Integer, nullable=False),
    Column("source", String(64), nullable=False),
    Column("volume", Integer, nullable=False),
    Column("manifest_path", Text, nullable=False),
    Column("signature", Text, nullable=False),
    Column("source_revision", String(64), nullable=False),
    Column("rows", Integer, nullable=False),
    Column("parts_json", Text, nullable=False),
    Column("adopted_at", Float),
    UniqueConstraint(
        "batch_id", "source", "volume", name="uq_source_manifests_volume"
    ),
)

batch_manifests = Table(
    "batch_manifests",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("batch_id", Integer, nullable=False),
    Column("source", String(64), nullable=False),
    Column("signature", Text, nullable=False),
    Column("source_revision", String(64), nullable=False),
    Column("revision_seq", Integer, nullable=False),
    UniqueConstraint("batch_id", "source", name="uq_batch_manifests_source"),
)

source_revision_ledger = Table(
    "source_revision_ledger",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("source", String(64), nullable=False),
    Column("revision_id", String(64), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("effective_revision", Integer, nullable=False),
    Column("state", String(16), nullable=False),
)

published_queries = Table(
    "published_queries",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("batch_id", Integer, nullable=False),
    Column("batch_tag", String(128), nullable=False),
    Column("record_json", Text, nullable=False),
    Column("signature", Text, nullable=False),
    Column("issued_at", Float, nullable=False),
    Column("created_seq", Integer, nullable=False),
)

harness_control = Table(
    "harness_control",
    metadata,
    Column("name", String(64), primary_key=True),
    Column("value", Text, nullable=False),
)

harness_reader_log = Table(
    "harness_reader_log",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("worker", String(64), nullable=False),
    Column("observed_tag", String(128)),
    Column("observed_rows", Integer),
    Column("at", Float, nullable=False),
)

Index("ix_batches_tag_unique", batches.c.tag, unique=True)
Index(
    "ix_volumes_batch_source_volume",
    volumes.c.batch_id,
    volumes.c.source,
    volumes.c.volume,
    unique=True,
)
Index("ix_volume_rows_volume_seq", volume_rows.c.volume_id, volume_rows.c.seq, unique=True)
Index(
    "ix_volume_parts_stream",
    volume_parts.c.volume_id,
    volume_parts.c.part_name,
)
Index(
    "ix_source_revision_ledger_source",
    source_revision_ledger.c.source,
    source_revision_ledger.c.revision_id,
    source_revision_ledger.c.revision,
)
Index("ix_published_queries_seq", published_queries.c.created_seq)
