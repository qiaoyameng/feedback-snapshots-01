# Settlement export samples (结算出件样件)

Runnable sample artifacts and regression tests for the settlement team,
built on this repository's `aiosqlite`.

## Contracts

- **Plain display (legacy)** — UTF-8 two-column CSV `id,amount`. The id is
  always text. Text amounts are preserved verbatim (`1.230`); integer fen
  amounts render as yuan (`123` → `1.23`). No note column.
- **New display** — UTF-8 three-column CSV `id,amount,note`. A valid empty
  note `""` renders as an empty field; SQL NULL renders as `(NULL)`.
- **Settlement raw value** — segmented JSON documents (`settlement-raw/v1`),
  published as immutable revisions. Each row keeps the source id type
  (`"007"` string vs `7` integer), the source amount and its unit
  (`yuan`/`fen`), so segments can be downloaded, reopened and posted again.

## Rules

- Text amounts allow at most 8 integer and 3 fraction digits.
  `12345678.0` keeps its one decimal and posts; a report containing
  `123456789.00` is rejected for posting, but historical pages can still
  recalculate it (`ledger.recalculate`).
- Posting is idempotent per (revision, row): a duplicated delivery of the
  same segment posts once; independent equal-amount items each post.
- Revisions are immutable snapshots: revision 1 keeps 123 fen even after
  revision 2 publishes 125 fen. Both the plain-text and the settlement
  raw-value products open per revision.
- Segmented re-reads stream with keyset pagination (`store.iter_segments`);
  a 100k-row revision never materializes the whole table in memory.

## Run

```sh
# produce the sample artifacts (plain/, display/, settlement/, ledger.csv)
.venv/bin/python -m settlement_samples.demo <output-dir>

# regression tests
.venv/bin/python -m unittest settlement_samples.tests.regression -v
```
