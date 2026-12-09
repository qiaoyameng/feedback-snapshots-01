---
title: Offline Archive
weight: 4
---

The offline archive keeps received Prometheus text snapshots and signed daily
reports so that a report can be reopened long after it was published. It is
useful when files arrive over an unreliable channel, a reporting run can be
interrupted, or a late file has to be added to an earlier business day.

The archive separates three things that are easy to confuse:

- **Content** — every received file is stored byte-for-byte under its SHA-256.
- **Batch identity** — a batch is the source's own batch id, never a file name.
  A resend is a duplicate. Different text under the same batch is a *pending
  correction* until it is explicitly approved. Files from different stations
  that happen to share a file name stay separate batches.
- **Report revision** — each signed revision records its batch ids, content
  hashes, sampling basis, statistics, citations and issue time. Earlier
  revisions remain readable after later corrections are approved.

```python
from prometheus_client.archive import Archive, ReportArchive

archive = Archive('/var/lib/reports/archive')
archive.ingest(data, source_name='station-a/2026-01-05.prom',
               batch_id='2026-01-05:station-a',
               received_at=1767657000.0)

reports = ReportArchive(archive)
reports.take_snapshot(
    '2026-01-05',
    batch_ids=['2026-01-05:station-a'],
    sampling={'requests_total': {'basis': 'verified', 'timestamp': 1767657000.0}},
    issued_at='2026-01-06T01:00:00Z',
)
```

## Sampling basis

`sampling` says how to read each sample's time. Without an entry, a sample is
`scrape_only` and only its collection time is known; it is listed as pending
and never contributes to a confirmed statistic. Use `verified` with the real
sampling timestamp when the sender supplies it. Entries may be keyed by metric
name, use `*` for all metrics, and use label names for finer groups:

```python
sampling = {
    'requests_total': {'basis': 'verified', 'timestamp': 1767657000.0},
    'queue_depth': {'basis': 'scrape_only'},
    '*': {'basis': 'verified', 'timestamp': 1767657000.0},
}
```

A sample verified for 23:50 on one day and filed at 01:00 the next day belongs
to the day it was actually sampled, not the arrival day. Such a *late* batch
is listed as pending until it is approved in a later revision for that same
business day using `approved_late=['2026-01-05:station-a']`. Approval never
moves a sample onto another day.

## Corrections

Reusing a batch id with different text returns `Receipt('conflict', ...)`. The
original text stays effective and the drop is visible through
`ReportArchive.pending_corrections(day)`. After an explicit
`archive.approve_correction(batch_id)`, the next snapshot uses the corrected
text; the old revision still opens with its original content.

## Interrupted runs

`take_snapshot` writes a draft first, then the revision, then atomically
replaces that day's index. If a run stops after the draft, the retry reuses the
draft's issue time and signs the same revision. If it stops after the revision
but before the index, the retry recognises the stored revision and only
publishes the index. Input facts are never applied twice, and the visible
revision's statistics, inputs and citations always agree.

Only the target day's directory is rewritten. Other days' files are left
alone, so adding a supplement to one day does not require reprocessing
unrelated dates. `replay_changes(before, after)` returns only the statistics
that genuinely changed between two revisions.

## API Reference

### `Archive(root)`

| Method | Description |
|--------|-------------|
| `ingest(data, source_name, batch_id=None, received_at=None)` | Store one received file and return a `Receipt`. Without `batch_id`, the station part of `source_name` plus the file name is used. |
| `batch(batch_id)` | Return the batch record: effective and original content hashes, source names, pending correction and first-seen day. |
| `approve_correction(batch_id)` | Make the pending correction the effective content for future revisions. |
| `pending()` | Return unapproved corrections for all batches. |
| `blob(content_hash)` | Return the exact stored bytes. |

### `ReportArchive(archive)`

| Method | Description |
|--------|-------------|
| `take_snapshot(day, batch_ids, sampling=None, approved_late=(), issued_at=None, note='')` | Sign and publish the next revision, or return the current one when nothing changed. |
| `current(day)` | Return the visible signed revision, or `None`. |
| `revision(day, revision)` | Return one signed revision and verify its signature. |
| `revisions(day)` | Return every published revision for the day. |
| `reopen(day, revision=None)` | Return `(revision, {batch_id:content_hash: bytes})` for audit or re-rendering. |
| `pending_corrections(day, revision=None)` | Advisory unapproved alternatives for the revision's inputs. |
| `days(week=None)` | Published days, optionally limited to one ISO week. |

All revision and content lookups read immutable files only, so a report can be
reopened while a later revision is being prepared.
