---
title: Evidence-Based Daily Reports
weight: 6
---

`prometheus_client.reporting` builds immutable daily reports from evidence
instead of from whichever series happens to be present in a scrape. It is
intended for a fleet where the same Prometheus label is reused by different
origins over time, and where start/stop of collection is controlled outside
the metric itself.

Four inputs are recorded separately in an append-only `EvidenceLedger`:

| Type | Records | Meaning |
|------|---------|---------|
| `ScrapeTicket` | `start` / `stop`, source, effective and received time | A request to start or stop collection. |
| `ReportReceipt` | coverage window, value, received time, validity | A report signed for by the receiver, including a measured zero. |
| `ProcessGeneration` | start/end and generation id | The lifetime of one exporter process. |
| `ExporterSample` | raw value, timestamp, source | A value exposed by an exporter. On its own it is not a valid report. |

```python
from datetime import datetime, timezone
from prometheus_client.reporting import (
    DailyReporter, EvidenceLedger, ReportPolicy, ReportReceipt, ScrapeTicket,
)

ledger = EvidenceLedger()
ledger.add(ScrapeTicket(
    ticket_id="start-1", site_id="site-a", action="start",
    effective_at=datetime(2026, 12, 10, 8, tzinfo=timezone.utc),
    received_at=datetime(2026, 12, 10, 8, tzinfo=timezone.utc),
    source="ops", label="K",
))
ledger.add(ReportReceipt(
    receipt_id="report-1", site_id="site-a",
    valid_from=datetime(2026, 12, 10, 8, tzinfo=timezone.utc),
    valid_to=datetime(2026, 12, 10, 9, tzinfo=timezone.utc),
    received_at=datetime(2026, 12, 10, 8, 5, tzinfo=timezone.utc),
    value=0.0, source="device", label="K",
))

reporter = DailyReporter(ledger, ReportPolicy())
issued = reporter.issue(
    "2026-12-10-0830",
    cutoff=datetime(2026, 12, 10, 8, 30, tzinfo=timezone.utc),
    report_start=datetime(2026, 12, 10, 8, tzinfo=timezone.utc),
    report_end=datetime(2026, 12, 10, 10, tzinfo=timezone.utc),
)
```

## Reported states

Each `(site_id, label, interval)` record carries one `ReportState`:

- `not_started`: no start ticket has taken effect for that interval.
- `true_zero`: a valid report receipt covers the interval and measured zero.
- `measured`: a valid report receipt covers the interval with a non-zero value.
- `stale`: collection had stopped, or the only sample came from an inactive
  process generation. The old exporter value is kept as `observed_value`.
- `missing`: no valid receipt covers the interval. A raw exporter zero remains
  `missing`; it is not promoted to a true zero.
- `pending_review`: start/stop ticket sources disagree. Each source keeps its
  own claim and ticket IDs for review.

A station and label are never merged: two origins that reuse the same label
remain separate `site_id` records. `coverage` and `gaps` show exactly which part
of an interval an adopted report covers.

## Issue and supplement

`issue()` only sees evidence received by its `cutoff`. Evidence that arrives
later stays invisible to that version. `supplement()` creates a new immutable
version based on a parent, and recomputes only the records touched by late
evidence. Unrelated sites and intervals reuse their parent entries unchanged,
which is visible in `recomputed_keys`.

```python
supplement = reporter.supplement(
    "2026-12-10-0830-supplement",
    parent_id="2026-12-10-0830",
    cutoff=datetime(2026, 12, 10, 10, tzinfo=timezone.utc),
)
```

## History and reconciliation

- `version.entry(site, label, interval)` reads one record in one version.
- `history(site, label, interval)` returns the record across versions.
- `daily_chart(site, label)` groups every interval across versions.
- `reconciliation(report_id)` reports the coverage window, every emitted value,
  adopted evidence, and evidence still pending review.
- `export()` returns a serializable ledger and version snapshot.

All datetimes are normalized to UTC. `Interval` is half-open: `[start, end)`.
