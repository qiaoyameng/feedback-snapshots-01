# Weekly Qualification Reports

`weekly_report` is a versioned, streaming weekly qualification report engine
built on `xlsxwriter`. It keeps a daily table, a weekly summary, a detail
table, the saved values, and the published workbook on **one publication
version**.

## Quick start

```python
from datetime import date
from weekly_report import Submission, WeeklyReportStore

store = WeeklyReportStore("reports/qualifications.sqlite")
store.ingest(
    Submission(
        document_id="doc-1",
        revision=1,
        ticket_no="T-100",
        valid_from=date(2026, 1, 1),
        valid_to=date(2026, 12, 31),
        service_date=date(2026, 12, 7),
        numerator=4,
        denominator=5,
    )
)

publication = store.publish("2026-W50")
values = store.read_values(publication.version)
week = store.query_week("2026-W50", version=publication.version)
```

## Value semantics

Every daily and weekly aggregate carries a numerator, a denominator, a
`detail_count`, and one of four statuses:

- `ok`: a positive numerator over a positive denominator.
- `true_zero`: records exist and the denominator is positive, but the
  numerator is genuinely zero.
- `not_computable`: records exist, but the denominator is zero.
- `no_data`: no countable records exist.

A true zero is never collapsed into "no data", and a missing ratio is never
written as `0`.

## Identity and revision rules

- A qualification identity is the ticket number together with its validity
  period. Two tickets with the same number but different validity periods are
  different qualifications, so an older ticket's value can't be attributed to
  a newer one.
- `document_id` is the confirmed identity of the incoming document.
- A resend is only accepted when its `revision` is strictly newer than the
  last accepted revision for the same identity. Older resends keep the
  original ledger.
- `revoke` and `restore` only change the ledger when `approved=True`.
  An approved revoke removes the qualification from the summary and detail
  table; an approved restore brings back its last submitted values.
- A revision that changes the service date moves the qualification. It is not
  counted twice in the old day or the old week.

## Versioned publication

`publish(week)` captures one ledger high-water mark (`ledger_seq`) and
materializes the daily rows, weekly row, and detail rows from that same
snapshot. The workbook is written from those rows in
`constant_memory` mode, then renamed atomically into a version-specific
filename. A `building` version is invisible to readers.

- `query_day(day)` and `query_week(week)` with no explicit version use the
  newest ready publication only when it includes every accepted event. If
  newer corrections or a newer seal exist, they fall back to a live snapshot
  whose daily and weekly values are still computed together.
- Passing `version=` pins the query to that publication.
- `read_values(version)` returns the saved daily, weekly and workbook values
  for one version, including the workbook fingerprint.
- `iter_details(version)` streams detail rows in bounded batches.

An interrupted publication leaves the previous ready workbook untouched. On
the next open, any leftover `building` row is marked `failed` and its partial
files are removed.

## Sealing

`seal_day(day)` freezes the day at the **latest ready publication's** values
and detail rows, or at the live snapshot if no publication exists. After a
day is sealed:

- Later submissions for that day are paused in `paused_events`; they don't
  change the sealed result.
- The sealed day stays readable through `query_day()`, through later
  publications, and through `iter_sealed_details()`.

Sealed bodies are copied with `INSERT ... SELECT` into `sealed_details`, and
live aggregates are computed in SQLite. Python only holds one aggregate row
at a time, so adding sealed days doesn't accumulate historical bodies in
process memory.

## Memory

The store is designed for hundreds of thousands of corrections:

- `ingest_many()` consumes the input iterable one record at a time and writes
  to SQLite in batches. It retains only counters, not the records.
- SQLite uses a bounded page cache, file-backed temp storage, and no mmap.
- Publication reads rows with `fetchmany()` and writes them with
  `xlsxwriter` in `constant_memory` mode, which keeps one row in memory at a
  time.

A 300,000-correction ingest stays well below the 160 MiB process cap.

## Administration

- `sealed_days(week)` lists sealed-day metadata.
- `paused_count(day)` reports paused submissions.
- `unseal_day(day)` removes a seal for an administrative correction.
- `publications(week)` lists ready versions.
- `open_workbook(version)` verifies the SHA-256, size, and ZIP integrity of a
  ready workbook before returning its path.
