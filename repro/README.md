# Gram -> milligram backfill reproduction

Run from the repository root:

```sh
.venv/bin/python -m repro.run
```

The driver creates each database in a fresh temp file and exercises real
Alembic `upgrade`/`downgrade` steps (`repro/versions/`).  It prints PASS/FAIL
per phase and exits non-zero if any assertion fails.  A run takes about a
minute on a laptop; most of it is the 100k-row warm-up and backfill.

## Layout

- `scenario.py` – schema seeding, live legacy writer, resumable backfill,
    reader policy (`read_value`), receipt/row verification helpers.
- `run.py` – phase driver, including the naive-failure controls.
- `verify.py` – framework-free assertions you can reuse from a REPL.
- `versions/0001_legacy.py` – legacy table (grams only).
- `versions/0002_add_mg.py` – additive milligram/source columns plus the
    `BEFORE UPDATE OF amount_grams` trigger that bumps `revision` and marks
    the row dirty.
- `versions/0003_backfill.py` – `backfill_progress` checkpoint and
    `derivation_receipts`.
- `versions/0004_cutover.py` – reader index; downgrade restores grams from
    `source_grams`, never from `amount_mg`.

## Data model

| column            | meaning |
| ----------------- | --- |
| `amount_grams`    | legacy source, written by old writers; NULL = unknown |
| `amount_mg`       | derived, NULL = unknown, 0 = real zero |
| `source_grams`    | gram value the derivation used |
| `source_revision` | row revision at derivation time |
| `revision`        | bumped by the trigger on every real gram change |
| `backfill_status` | `done` only after the derived value was committed |

A milligram value is trusted only when
`backfill_status = 'done'` **and** `source_grams IS amount_grams` **and**
`source_revision = revision`.  Otherwise the reader falls back to
`amount_grams * 1000` (or `NULL` for unknown), so a stale milligram is never
displayed.

## Downgrade

`0004_cutover.downgrade()` writes `amount_grams = source_grams` for rows
whose derivation is still valid.  It never divides `amount_mg` by 1000, so a
real zero stays `0` and an unknown stays `NULL`.  Rows the backfill never
verified keep their existing `amount_grams`.

## Backfill semantics

- Forward scan in primary-key order with a durable `last_pk` checkpoint.
- Each chunk takes `BEGIN IMMEDIATE`, writes receipts, then updates rows and
  commits; the short transaction bounds how long a concurrent legacy writer
  can wait.
- Rows below the checkpoint that a writer corrected are re-scanned and
  reprocessed; completed rows with an unchanged source are skipped.
- A completed `done = 1` checkpoint does not stop repair passes: a later
  correction still marks the row dirty and the next pass derives it again.

## What the naive controls show

Each naive control uses its own real SQLite database and fails in the
reported way:

1. `COALESCE(amount_grams, 0)` backfill stores `0` for both unknown and a
   real zero.
2. A downgrade using `amount_mg / 1000` turns a real zero the backfill never
   reached into `NULL`.
3. An unconditional reader keeps serving a stale `amount_mg` after the
   source changed.
4. A repeat backfill with no source revision overwrites a previously
   correct row.
