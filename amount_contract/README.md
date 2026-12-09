# Amount warehouse contract

This workspace implements a versioned settlement contract for 金额仓 message
rows, plus an Alembic timeline and a reproducible acceptance harness.

## Declarations

Staging is lossless.  `source_message_old` (legacy declarations) and
`source_message_new` (new declarations) carry:

- `amount_carriers`: which amount carriers were supplied (`minor`, `decimal`
  or both).  A listed column that is NULL is an explicit source NULL; an
  unlisted column is absent.
- `currency_present` and `row_version_present`: whether those fields were
  supplied at all.
- `native_carriers`: which parts of the original credential were supplied.
  New declarations have no `amount_origin` column; origin is implicit and
  the credential is still required.

No carrier is rounded.  Decimal text with more than two fractional digits is
rejected; `amount_minor` is treated as an exact integer string.

## Dispositions

| Input | Result |
| --- | --- |
| Same amount value in old and new carriers, exact credential | accepted |
| Legacy absent or explicit NULL amount/currency | review |
| New absent or explicit NULL amount/currency | rejected |
| Missing/blank new amount or credential | rejected |
| Amount and native credential disagree | rejected |
| Over-precise or malformed decimal | rejected |
| Unknown declaration epoch | review |
| Merged correction violates any whole-row CHECK | rejected |

Corrections in `correction_inbox` are merged into the current contract row
before validation.  A lone field that is legal on its own but illegal after
merging is rejected as `whole_row`, with the failing constraint names.
Accepted corrections advance `row_version`, write `correction_audit`, and
retain the signed original amount in `superseded_*` and `source_backup`.

Re-importing a row that already has a signed corrected amount never overwrites
it: an agreeing re-import is recorded as `already_settled`, and a conflicting
legacy value is held for `corrected_row_conflict` review.

Same-ID supplements that agree with the settled row are accepted without
replacing the corrected amount.  Supplements that disagree are held for manual
review (`mixed_epoch_conflict`).

## Timeline

- `0001_legacy_warehouse`: legacy staging, inbox, decisions, audit, archives.
- `0002_amount_contract`: new staging lane, settled contract with whole-row
  CHECK constraints, declaration control, and a SQLite batch rebuild that adds
  `settled_on` while preserving all constraints.

PostgreSQL offline generation uses no live connection:

```sh
AMOUNT_CONTRACT_URL=postgresql://u:p@localhost/db \
  python -m alembic -c alembic.ini upgrade head --sql
AMOUNT_CONTRACT_URL=postgresql://u:p@localhost/db \
  python -m alembic -c alembic.ini downgrade head:0001_legacy_warehouse --sql
```

## Acceptance

```sh
scripts/acceptance.sh
```

The script runs PostgreSQL offline SQL generation, SQLite upgrade/ingest/
correction/downgrade/readback, a 100,000-row import with 317 sparse
corrections, and the regression suite.  Reports are written to `.work/`.

Expected large-run result: full import reads 100,000 rows; local
revalidation reads 317 source rows plus 317 contract rows (634 total,
0.634%, about 158x below the full import); 158 corrections are accepted;
159 are rejected as no-ops or whole-row envelope violations; all rejected
targets and neighbouring rows are unchanged.  A signed original amount
remains queryable through `correction_audit` and `source_backup`.

The environment's pinned `.venv` has SQLAlchemy but no pytest.  Tests and the
runner therefore also work under an interpreter with pytest installed; the
pinned runtime supports the CLI paths without pytest.
