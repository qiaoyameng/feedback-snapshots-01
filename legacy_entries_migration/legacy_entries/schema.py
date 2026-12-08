"""Canonical SQL for the legacy ``entries`` archives and the target schema.

Two historical starting structures are supported:

* ``LEGACY_A`` stores a nullable text ``code`` only.
* ``LEGACY_B`` additionally carries ``legacy_alias``, a column that was only
  ever used to transition data into the new model and is deprecated there.

Both archives share an expression-backed partial unique index.  Its text is
kept in one constant so that the migration can recreate it *verbatim*.  The
single-quoted ``'code'`` token is deliberate: SQLite, for backwards
compatibility, coerces a string literal in index-column position into the
column identifier ``code``.  Re-expressing it as a "real" literal would change
the index contents, so it must never be normalised.
"""

from __future__ import annotations

TABLE = "entries"
TEMP_TABLE = "_rehome_entries_new"
PLAIN_INDEX = "ix_entries_code"
EXPRESSION_INDEX = "ux_entries_lookup"
ORIGIN_TABLE = "_entries_migration_origin"
# Remembers which rows originally had a NULL code so the NOT NULL backfill can
# be reversed losslessly on downgrade.  Only NULL-code ids are stored.
NULLCODE_TABLE = "_entries_migration_nullcode"

ACTIVE = "active"

# Business rule introduced by the new schema: codes are mandatory and must be
# upper-case alphanumeric, between 2 and 16 characters.
SHAPE_CHECK_NAME = "ck_entries_code_shape"
SHAPE_GLOB = "[A-Z0-9]*"
# Every character must be upper-case alphanumeric.  The negated GLOB class
# rejects embedded separators such as '_' that a trailing '*' would otherwise
# admit, while the leading class and the length bound anchor both ends.
SHAPE_CHECK_SQL = (
    f"CONSTRAINT {SHAPE_CHECK_NAME} CHECK ("
    f"code GLOB '{SHAPE_GLOB}' "
    f"AND code NOT GLOB '*[^A-Z0-9]*' "
    f"AND length(code) BETWEEN 2 AND 16)"
)

# The expression index is identical in every schema.  It mixes, on purpose:
#   * a real column reference          -> lower(code)
#   * a same-name string token         -> 'code'   (SQLite identifier quirk)
#   * a quoted, different identifier   -> "status"
#   * a partial predicate              -> WHERE status = 'active'
EXPRESSION_INDEX_SQL = (
    f"CREATE UNIQUE INDEX {EXPRESSION_INDEX} ON {TABLE} ("
    f"lower(code),'code',\"status\") WHERE status = '{ACTIVE}'"
)
PLAIN_INDEX_SQL = f"CREATE INDEX {PLAIN_INDEX} ON {TABLE}(code)"

# ---------------------------------------------------------------------------
# Legacy structures
# ---------------------------------------------------------------------------
LEGACY_A_CREATE = f"""
CREATE TABLE {TABLE} (
    id INTEGER PRIMARY KEY,
    code TEXT,
    status TEXT NOT NULL DEFAULT '{ACTIVE}'
)
"""

LEGACY_B_CREATE = f"""
CREATE TABLE {TABLE} (
    id INTEGER PRIMARY KEY,
    code TEXT,
    legacy_alias TEXT,
    status TEXT NOT NULL DEFAULT '{ACTIVE}'
)
"""

LEGACY_INDEXES_SQL = (PLAIN_INDEX_SQL, EXPRESSION_INDEX_SQL)

# ---------------------------------------------------------------------------
# Target structure
# ---------------------------------------------------------------------------
NEW_CREATE = f"""
CREATE TABLE {TABLE} (
    id INTEGER PRIMARY KEY,
    code TEXT NOT NULL,
    note TEXT,
    status TEXT NOT NULL DEFAULT '{ACTIVE}',
    {SHAPE_CHECK_SQL}
)
"""

NEW_COLUMNS = ("id", "code", "note", "status")
LEGACY_A_COLUMNS = ("id", "code", "status")
LEGACY_B_COLUMNS = ("id", "code", "legacy_alias", "status")

# Backfill for legacy rows whose code is NULL so the NOT NULL contract holds.
# 'UNK' + nine zero-padded id digits is 12 characters of [A-Z0-9], satisfying
# the new shape check as well.
BACKFILLED_CODE = f"COALESCE(code, 'UNK' || printf('%09d', id))"


def upgrade_select(variant: str) -> str:
    """Projection from a legacy table into the new column order."""
    if variant == "a":
        note_expr = "NULL"
    elif variant == "b":
        # Salvage the transitional column instead of dropping its data.
        note_expr = "legacy_alias"
    else:  # pragma: no cover - defensive
        raise ValueError(f"unknown legacy variant: {variant!r}")
    return (
        f"SELECT id, {BACKFILLED_CODE} AS code, {note_expr} AS note, status "
        f"FROM {TABLE}"
    )


def downgrade_select(variant: str) -> str:
    """Projection from the new table back into a legacy column order.

    Rows whose code was backfilled on upgrade are restored to NULL using the
    ``_entries_migration_nullcode`` backup, making the round trip lossless.
    """
    restored_code = (
        f"CASE WHEN n.id IS NOT NULL THEN NULL ELSE e.code END AS code"
    )
    if variant == "a":
        return (
            f"SELECT e.id, {restored_code}, e.status FROM {TABLE} e "
            f"LEFT JOIN {NULLCODE_TABLE} n ON n.id = e.id"
        )
    if variant == "b":
        return (
            f"SELECT e.id, {restored_code}, e.note AS legacy_alias, e.status "
            f"FROM {TABLE} e LEFT JOIN {NULLCODE_TABLE} n ON n.id = e.id"
        )
    raise ValueError(f"unknown legacy variant: {variant!r}")  # pragma: no cover


def legacy_create(variant: str) -> str:
    if variant == "a":
        return LEGACY_A_CREATE
    if variant == "b":
        return LEGACY_B_CREATE
    raise ValueError(f"unknown legacy variant: {variant!r}")  # pragma: no cover


def legacy_columns(variant: str) -> tuple[str, ...]:
    if variant == "a":
        return LEGACY_A_COLUMNS
    if variant == "b":
        return LEGACY_B_COLUMNS
    raise ValueError(f"unknown legacy variant: {variant!r}")  # pragma: no cover
