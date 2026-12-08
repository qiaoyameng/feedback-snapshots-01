# Legacy `entries` archive migration

A self-contained, test-driven SQLite migration that upgrades **two** legacy
`entries` table structures to one required new structure, and downgrades each
one back to its exact original form.

## The two historical structures

| Variant | Columns | Notes |
| --- | --- | --- |
| `a` | `id, code (nullable TEXT), status` | text code only |
| `b` | `id, code (nullable TEXT), legacy_alias, status` | adds a transitional `legacy_alias` column |

Both share an expression-backed **partial unique index**
`ux_entries_lookup`:

```sql
CREATE UNIQUE INDEX ux_entries_lookup ON entries (
    lower(code), 'code', "status"
) WHERE status = 'active'
```

and a plain index `ix_entries_code(code)`.

### The `'code'` token is deliberate

In index-column position SQLite coerces a single-quoted string literal into
the column identifier (`code`), for backwards compatibility.  So the index is
effectively keyed on `(lower(code), code, status)`.  "Normalising" `'code'`
into a real literal (e.g. `('code' || '')`) changes the index contents and its
uniqueness behaviour.  The migration therefore recreates the index
**verbatim** from one SQL constant (`legacy_entries/schema.py`) and asserts the
stored `sqlite_master.sql` is byte-identical before and after a round trip.

## The target structure

```sql
CREATE TABLE entries (
    id INTEGER PRIMARY KEY,
    code TEXT NOT NULL,                                   -- was nullable
    note TEXT,                                            -- legacy_alias salvaged here (variant b)
    status TEXT NOT NULL DEFAULT 'active',
    CONSTRAINT ck_entries_code_shape CHECK (
        code GLOB '[A-Z0-9]*'
        AND code NOT GLOB '*[^A-Z0-9]*'
        AND length(code) BETWEEN 2 AND 16
    )
)
```

* `legacy_alias` is dropped; its values move to `note`.
* `code` becomes `NOT NULL` with an upper-case alphanumeric shape rule.
  Pre-existing NULL codes are backfilled to `UNK` + zero-padded `id`, and the
  affected ids are recorded in `_entries_migration_nullcode` so a downgrade
  restores the NULLs losslessly.
* The plain and expression indexes are recreated with identical semantics.

## Why not Alembic `batch_alter_table`

Stock batch "move and copy" is unsafe here, for two concrete reasons:

1. SQLAlchemy reflection **skips expression-based indexes**, so a reflected
   rebuild silently drops `ux_entries_lookup`.
2. `ApplyBatchImpl._create` renames the temporary table to its final name
   *before* rebuilding the indexes.  A failure while creating an index leaves
   an incomplete table already promoted to the official name.

Instead `legacy_entries/engine.py` drives a **raw `sqlite3` connection** with
explicit `BEGIN IMMEDIATE` / `SAVEPOINT` / `COMMIT` / `ROLLBACK`.  SQLite
rolls DDL back, so the entire re-home is one atomic transaction:

1. create and populate the replacement table (old table untouched);
2. `DROP` the old table (also frees its global index names) and `RENAME` the
   replacement into place — the swap is internal to the transaction;
3. recreate the plain index, then the expression index inside a **savepoint**
   that retries once if its first build fails;
4. record / clear the migration-origin metadata;
5. commit.  An independent WAL reader still sees the old structure until this
   point, and on any error everything rolls back with no promoted temp table.

WAL mode is enabled so readers never block on the open writer transaction.

## Layout

```
legacy_entries_migration/
  alembic_migration.ini
  alembic/
    env.py
    script.py.mako
    versions/0002_entries_rehome.py
  legacy_entries/
    schema.py      # canonical SQL constants and projections
    engine.py      # atomic raw-connection re-home, retry, disk/plan helpers
    fixtures.py    # reproducible legacy archives + an unrelated same-name table
    checks.py      # independent-connection structural/behavioural verifiers
  tests/           # stdlib unittest suite (no third-party test dependency)
  run_tests.py
```

The Alembic revision opens its **own independent raw connection** to the file
named by the configured URL (`engine.sqlite_path`), keeping the structural
transaction separate from Alembic's version-table bookkeeping.

## Running

```sh
# full suite (unittest; uses the repository's .venv)
PYTHONPATH=. ../.venv/bin/python run_tests.py

# real Alembic CLI against a chosen database
LEGACY_ENTRIES_DATABASE_URL="sqlite:////abs/path/app.db" \
  ../.venv/bin/alembic -c alembic_migration.ini upgrade head
LEGACY_ENTRIES_DATABASE_URL="sqlite:////abs/path/app.db" \
  ../.venv/bin/alembic -c alembic_migration.ini downgrade base

# force one expression-index build failure to exercise the savepoint retry
LEGACY_ENTRIES_INJECT_INDEX_FAILURE=true \
LEGACY_ENTRIES_DATABASE_URL="sqlite:////abs/path/app.db" \
  ../.venv/bin/alembic -c alembic_migration.ini upgrade head
```

## What the tests prove

* both starting structures become the exact target, and downgrade restores the
  exact origin variant, with row-by-row lossless fidelity (including NULL
  codes and the variant-`b` transitional column);
* historical row counts, the two query plans (`EXPLAIN QUERY PLAN`), status
  filtering, legal inserts, NOT NULL/shape rejections, and partial-unique
  conflicts (active duplicate rejected; archived duplicate allowed);
* the expression index SQL is byte-identical across the round trip and an
  unrelated table that reuses the same `code`/`'code'` names is untouched;
* an injected expression-index failure is retried inside a savepoint and still
  commits; an unrecoverable failure and a pre-commit failure roll everything
  back with no temporary table promoted;
* on a 100,000-row archive, each path really upgrades and rolls back once, the
  extra peak stays within two full table+index rebuilds, and a concurrent
  legacy reader's single-query wait stays well under five seconds.
