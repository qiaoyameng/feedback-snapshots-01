# Daily report archive

`daily_archive` archives polymorphic daily-report intake into SQLite and serves
detail and browsing reads. It is independent from `cattrs`; it lives in the same
source tree only for packaging convenience.

## Intake

A report is a JSON object with a stable report id and a list of items:

```json
{
  "report_id": "daily-2026-12-12",
  "items": [
    {"item_id": "N-A", "category": "numeric", "code": 2},
    {"item_id": "N-B", "category": "numeric", "code": "02"},
    {"item_id": "N-C", "category": "numeric", "code": 10},
    {"item_id": "N-D", "category": "numeric", "code": null},
    {"item_id": "T-A", "category": "text", "code": "10"},
    {"item_id": "T-B", "category": "text", "code": "2"},
    {"item_id": "T-C", "category": "text", "code": null},
    {"item_id": "U-1", "category": "unconfirmed", "code": 42}
  ]
}
```

The original JSON scalar is preserved verbatim: `2` stays an integer, `"02"`
stays a string with its leading zero, and a missing code stays `null` with an
empty display. Re-archiving the same `report_id` replaces that report in one
transaction.

## Ordering

Items are ordered by this total key, which is also the index order:

1. region: numeric (0), then text (2); items with an unconfirmed category stay
   out of the browsing order entirely
2. missing flag inside the region: present codes first, missing codes last
3. the region's value: numeric values compare numerically, text values compare
   lexicographically
4. original item id, which is unique inside a report

So a numeric `2` precedes a numeric `10`, while text `"10"` precedes text `"2"`.
Two items with the same numeric value are separated by item id.

## Reads

`Archive.page(report_id, PageRequest(limit=..., after=SourceIdentity(...)))`
reads a keyset page. `previous` and `next` are the anchors' immediate
neighbors; `continuation` is the identity to pass to the next page. A display
code is never a cursor: `find_by_display` returns every match, and
`locate(display_code=...)` raises `AmbiguousCodeError` unless exactly one item
matches.

`Archive.neighbors(identity, limit=10)` is the late-database locator. It reads
the anchor and both directions with indexed range scans and reports
`read_stats.vm_steps`, `read_stats.source_rows` and the cursor region alongside
the results.

## Command line

```sh
daily-archive --db archive.sqlite3 ingest report.json
daily-archive --db archive.sqlite3 show N-B --report-id daily-2026-12-12
daily-archive --db archive.sqlite3 find 2 --report-id daily-2026-12-12
daily-archive --db archive.sqlite3 page --report-id daily-2026-12-12 --after N-B
daily-archive --db archive.sqlite3 check
```

## Tests

```sh
.venv/bin/python -m pytest -q -o addopts= tests/test_daily_archive.py
```
