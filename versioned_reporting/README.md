# Versioned warehouse reporting

A small, fully executable reference implementation of the "East Plant" reporting
scenario. It is self-contained (Python standard library + SQLite) and does not
modify the Tortoise ORM package; it demonstrates the data/versioning guarantees
the scenario asks for.

## Scenario mapping

| Scenario fact | Implementation |
| --- | --- |
| Two parks both called `东厂` | `park.display_name` is not unique; `park.code` (`P`, `Q`) is the identity |
| P supplies 12: A 4, B 8 | two `receipt_line` rows in batch `P-001` |
| A has two matching material tags | two `receipt_tag` rows on one receipt; tags are snapshotted, never joined into totals |
| Q's delivery note names its only C warehouse, 7 | `receipt_line` Q/C in batch `Q-001` |
| A 5-piece receipt only says `东厂` | batch `U-005`, receipt `RCV-U-005`, status `pending`, in the `unattributed` scope |
| Original report: A 4, B 8, C 7, unknown 5 | P v1, Q v1 + the separate `unattributed` v1 |
| B is later deactivated | new immutable `roster_version`; P v2 reports A 4 and pending 8 |
| Old and new versions both queryable | every `report_version` keeps its own `report_line` snapshot |
| Receipt later confirmed as Q/C | `clarify_receipt` updates only Q and republishes Q once; old Q v1 still shows C 7 |
| Old version still shows it was pending | old `unattributed` v1 is never mutated; current pointer becomes `resolved` |
| Paginating P while B is deactivated | pages are pinned to the `version_id`/cursor of the first page |
| Abort between subtotal and member confirmation | draft is invisible; `recover` removes it and the last published version stays readable |
| 200k unrelated receipts | scoped source reads hit `(park_id, batch_id)`; `ReadMeter` proves only the scoped rows reach the reporter |
| Audit who adopted which version | `report_emission` records version id, issue time, issuer, and query scope |

## Layout

```text
versioned_reporting/
  schema.py          explicit SQL schema and indexes
  service.py         publish / query / clarify / recover / audit / verify
  cli.py             demo and query CLI
  tests/test_service.py
```

## Quick start

```bash
# full scenario with 200k unrelated receipts + JSON evidence artifacts
# (writes demo.sqlite and out/*.json)
.venv/bin/python -m versioned_reporting.cli --db demo.sqlite demo --out out

# inspect current reports
.venv/bin/python -m versioned_reporting.cli --db demo.sqlite report P
.venv/bin/python -m versioned_reporting.cli --db demo.sqlite report Q
.venv/bin/python -m versioned_reporting.cli --db demo.sqlite history

# clarify the pending receipt once (second attempt exits with code 2)
.venv/bin/python -m versioned_reporting.cli --db demo.sqlite clarify RCV-U-005 Q C \
  --applied-by shift-lead

# publish a new version after a roster change
.venv/bin/python -m versioned_reporting.cli --db demo.sqlite deactivate P B
.venv/bin/python -m versioned_reporting.cli --db demo.sqlite publish P --batch P-001

# verify the scenario invariants
.venv/bin/python -c "from versioned_reporting import connect, verify_all; \
  import json; print(json.dumps(verify_all(connect('demo.sqlite')), ensure_ascii=False, indent=2))"

# tests
PYTHONPATH="$PWD:$PWD/.venv/lib/python3.12/site-packages" \
  /Library/Frameworks/Python.framework/Versions/3.14/bin/python3 -m pytest -p no:rerunfailures -q versioned_reporting/tests
```

The checked-in `out/` directory was produced by the demo command above and
contains the concrete evidence for each requirement:

| Artifact | Evidence |
| --- | --- |
| `01_original_p.json`, `02_original_q.json`, `03_unattributed.json` | original published versions |
| `04_original_totals.json` | A 4 / B 8 / C 7 / unattributed 5; A has exactly one line with two tags |
| `05_p_first_page.json`, `07_p_continued_old_cursor.json` | P page 1 then continuation after B deactivation, still on P v1 |
| `07b_second_connection_old_p.json` | a second connection reads the same old P version |
| `08_current_p.json` | current P: A 4, pending 8 |
| `09_current_q_unchanged.json` | Q is still the original C 7 before clarification |
| `10_clarify.json`, `11_q_after_clarify.json` | Q clarified once, current C 12 |
| `11b_p_after_clarify.json` | P is unaffected by the Q clarification |
| `12_unattributed_after.json` | the old unattributed obligation is resolved |
| `14_abort.json`, `15_read_after_abort.json`, `16_recover.json` | abort after subtotal, reopen reads last published version, recovery removes only the draft |
| `19_read_meter.json`, `20_read_plan.json` | only 2 source rows materialized out of 200,004; indexed search |
| `24_emissions.json` | two P issues and one Q issue with timestamps and version ids |
| `25_clarify_again.json` | duplicate clarification rejected without a new version |
| `26_verify.json` | all scenario invariants pass |

## Guarantees

**Published versions are immutable.** A `report_version` row is created as a
`draft`, its `report_line` snapshot is written, and only then does one
transaction flip `status` to `published` and update `scope_pointer`. Readers
query `status = 'published'` and never see a draft.

**Tags cannot duplicate quantities.** Report totals come from `report_line`,
one row per signed receipt. `tag_codes` is a JSON snapshot used only for display
and audit; the live `receipt_tag` table is consulted separately when tag-source
detail is requested.

**Roster and warehouse attribution are snapshotted.** `roster_version` is
append-only. A report line stores the resolved `warehouse_code` plus the
`source_warehouse_code`; deactivating B turns the B quantity into a pending
bucket in the new version without rewriting the old one.

**Pagination is version-pinned.** `query_version(version_id, after=cursor)`
uses the stable `(sort_key, id)` keyset. A continuation page keeps reading the
version that produced the cursor even after a newer version is published.

**Clarification is exactly once.** `clarification.receipt_id` is `UNIQUE`; the
guard row, source attribution, and new Q version commit in one transaction.
A duplicate attempt raises `AlreadyClarified` and creates no version.

**Aborts leave the last published version readable.** `recover_incomplete`
deletes only drafts; published versions and scope pointers are untouched.

**Read scope is measurable.** `ReadMeter` records the SQL and receipt ids the
reporting process actually materialized. `scoped_read_plan` and
`count_scoped_source_rows` prove the `(park_id, batch_id)` index is used and
that the 200k unrelated rows stay unread.

**Audit is real.** `report_emission` stores version id, issuer, issue time,
purpose, query scope, and receipt-time window, so two report issues can be
compared without relying on paper totals.
