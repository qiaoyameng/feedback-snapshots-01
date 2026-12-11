# Two-day Crew Daily Settlement

The `databases.settlement` package implements the fixed-window 班组日结
(crew daily settlement) report and its stable paginated work-order feed on
top of `Database`.

The report only ever reads the most recent two-day window.  It turns inbound
work-order deliveries into deduplicated canonical facts, classifies each
crew, and keeps paginated traversal stable when new same-timestamp deliveries
arrive while a report is open.

## Domain rules

The bundled sample (`databases.settlement.schema`) contains:

- Crews `A`, `B`, `C`, `D`.
- Crews `A` and `B` each have one work order numbered `17` with the exact same
  timestamp.  The work-order number is **not** unique across crews, so it
  cannot be used alone as a pagination cursor.
- `B`'s inbound delivery is redelivered once with the same delivery key.
  Deduplication collapses the two raw rows to one canonical `B` fact.
- Crew `C` is in confirmed scope, is already covered, and has no attendance
  rows: the formal result is **confirmed zero** (`confirmed_zero`,
  `attendance_count = 0`).
- Crew `D` has a coverage record whose inclusion is unconfirmed: the result
  is **covered pending review** (`pending_review`) with
  `attendance_count = None`.  Unknown attendance is never rendered as zero.

The formal two-day settlement therefore contains one canonical order for `A`
and one for `B`, `C` as confirmed zero, and `D` as pending review.

## Full report

```python
from databases import Database
from databases.settlement import build_daily_settlement

async with Database("sqlite+aiosqlite:///settlement.db") as database:
    report = await build_daily_settlement(
        database,
        window_start="2026-12-10T00:00:00+08:00",
        window_end="2026-12-12T00:00:00+08:00",
    )

    report.total_orders            # 2 (A=1, B=1 after redelivery dedup)
    report.confirmed_zero_codes    # ["C"]
    report.pending_review_codes    # ["D"]
    report.team("C").status        # TeamStatus.CONFIRMED_ZERO
    report.team("D").attendance_count  # None
```

`SettlementReport` and `TeamSettlement` support attribute, mapping
(`report["totals"]`), and `to_dict()` access.

## Stable keyset pagination

Pagination orders canonical facts by the composite, total-order key
`(order_no, occurred_at, rowid)` — work-order number is the pagination axis
and the trailing `rowid` tie-breaker resolves the identical `17`/timestamp
collision between crews A and B, so both `17` rows are visited exactly once
instead of skipping the duplicate number.

```python
from databases.settlement import SettlementService

service = SettlementService(database, page_size=1)
pager = service.pager(window_start, window_end, page_size=1)

first = await pager.first_page()   # page query + snapshot summary = 2 queries
second = await pager.next_page(first.cursor)   # exactly 1 page query
```

The first page's summary query returns a snapshot watermark
(`snapshot_max_rid`, the maximum kept `rowid` in the window).  Every later
page pins `rid <= snapshot_max_rid` together with the keyset lower bound.
Rows inserted after the first page (including a next batch with the same
timestamp) therefore cannot duplicate or displace the open traversal; the
continuation yields the original material exactly.  Opening a new pager or a
new report computes a fresh watermark and includes the newly arrived batch.

For a stateless style, `paginate_work_orders(...)` walks every page and
returns all canonical facts; the per-team counts and grand total agree with
`build_daily_settlement(...)` for the same window and material.

## Query and read scope

- First load executes at most two `SELECT` statements; each following page
  executes one (the budget allows at most two).
- The window predicate and the keyset/cutoff predicates are pushed into SQL.
  The canonical schema includes
  `idx_work_orders_window (occurred_at, team_code, order_no, id)`, so SQLite
  uses an index range scan (`SEARCH ... USING COVERING INDEX`); adding
  200,000 historical rows outside the window does not change the fixed-window
  read plan or the rows transferred to Python.

Use `databases.settlement.record_queries(database)` (or the `FetchSpy`
pattern in `tests/test_daily_settlement.py`) to count statements and rows.

## Custom schemas

`TableSpec` maps every table and column name, allowing the same engine to run
against an existing schema with different names.  Set `has_delivery_key=False`
to deduplicate on the natural identity
`(team_code, order_no, occurred_at)` when no delivery key column exists.

## Checks

```sh
.venv/bin/python -m pytest -q -o addopts= tests/test_daily_settlement.py
```

The suite covers the A/B/C/D classification, pagination/report consistency for
page sizes 1/2/3, the query budget, the 200,000-row window-scale case and
query plan, the late same-timestamp batch stability rule, custom table
names, and all compatibility import paths.
