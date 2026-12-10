# 价格目录发布核对 (price-catalog publishing ledger)

A small, self-contained model of the supplier price-catalog workflow, built to
answer two audit questions:

1. On each published page, which column was actually adopted — the formal
   column (正式价) or the trial column (试算价)?
2. In exactly which release did item B leave the catalog?

## Rules encoded

- Feeds are `incremental`, `half_page` or `full`. Partial feeds (incremental
  and half-page) can only upsert items; an item missing from them is never
  revoked.
- A `full` feed revokes missing items only when that feed explicitly carries
  `authorize_absence_revocation=True`. A full feed without the authorization
  keeps every absent item.
- Finance can sign a standalone manual correction that overrides one formal
  price. The correction stays in force until it is cancelled; after
  cancellation the feed's formal value shows again.
- Every publication is an immutable snapshot. Both columns are printed on the
  page, the adopted column is marked (`data-column`, "采用栏"), and each row
  links the feed/correction evidence behind its value. Historical releases and
  their evidence stay openable even after later changes.

## The replayed week (`catalog/scenario.py`)

| Release | Date / kind | A formal | A trial | B | Note |
| ------- | ----------- | -------- | ------- | - | ---- |
| R1 | Mon workday | 10 | 10.5 | present | full-page catalog resumed |
| R2 | Sat weekend | **8** (correction C1) | 9.5 | present | half-page feed H1 misses B; partial feed cannot revoke |
| R3 | Sat weekend | **8** (C1 still wins) | 9.5 | present | full feed F2 carries formal 9 but revocation not authorized |
| R4 | Sun weekend | **8** (C1 still active) | 9.5 | **absent** | authorized complete full feed F4; B leaves here |
| R5 | Sun weekend | **9** (C1 cancelled) | 9.5 | absent | manual correction removed; feed formal 9 shows |

Answers:

- The adopted column on every row is the formal column; while C1 is active the
  formal value is the signed 8, after cancellation it is the feed's 9. Monday's
  workday 10 is never touched.
- B remains in R1–R3 and leaves in **R4**, the first release backed by a
  complete full directory with explicit absence-revocation authorization.
  `CatalogLedger.release_where_left("B")` returns `"R4"`.
- The weekend pages R2/R3 still display the historically published 8 together
  with the signed basis, and remain openable from the history index.

## Usage

```sh
# replay the week, write HTML pages, print the audit summary
PYTHONPATH=. python3 -m catalog.scenario

# run the test suite (15 tests)
PYTHONPATH=. python3 -m pytest tests/test_catalog.py -q -p no:rerunfailures
```

Generated pages land in `catalog_pages/`: one HTML file per release plus
`index.html` linking every historical release. `catalog/render.py` parses
those pages back with html5lib so the adopted column, prices, correction id
and evidence can be verified directly from the page.
