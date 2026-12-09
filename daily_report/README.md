# daily_report

DST-safe, versioned **device × local-shift-day** coverage reports backed by
MongoDB (PyMongo).  This package is the solution to the GSB1109-PERSONAL-62954
daily-report scenario.  It is intentionally self-contained: the core interval
and version logic is pure Python and fully testable without a database;
`MongoStore` is the PyMongo persistence adapter.

## Problem semantics (from the brief)

- Devices push many measurement intervals into MongoDB.  A daily report is
  keyed by **device and local shift**, and a night shift crossing midnight
  must stay inside one shift-day account.
- On a DST fall-back night one wall-clock hour repeats; two records can show
  identical display times while being two disjoint real UTC intervals.  All
  arithmetic therefore uses timezone-aware UTC instants; local wall time is
  only used to derive shift windows.
- A later-signed correction covering two days revises both day accounts
  atomically (one immutable signed version + one atomic head-pointer flip).
- Overlapping/replayed intervals and correction overlaps are unioned, never
  summed, so duplicated parts are counted once.
- Time not covered by observations is split into **explicit downtime**
  (authoritative downtime records/corrections) and **unobserved** (no data and
  no declared stop); uncovered time is never silently called downtime.
- Signed report versions are immutable and each can be reopened into an
  independent draft.
- A late-arriving supplement with an *older authoritative signing time* is
  stored but cannot override already-signed newer records.  Correction
  precedence is `(authority_at, authority_seq)` applied oldest-first, so newer
  directives win regardless of ingestion order.
- Adding one small segment only re-queries the shift window(s) it intersects.
  On 300,000 segments the measured re-query volume is ~0.33% of a full
  recompute (limit 10%), and the incremental grid is cell-for-cell identical
  to a full recompute of the same state.

## Layout

- `timegrid.py` — `ShiftSchedule`, `TimeWindow`, DST helpers (`zoneinfo`).
- `intervals.py` — half-open interval union / clipping / subtraction and the
  three-bucket `partition_window` (covered / explicit downtime / unobserved).
- `model.py` — `SegmentRecord`, `DowntimeRecord`, `CorrectionDocument`,
  `DayAccount`, `ReportVersion`, `ReportDraft`, `RecomputeStats`, grid
  equality.
- `resolve.py` — pure per-day resolution with authority-ordered corrections.
- `store.py` — `Store` protocol and thread-safe `MemoryStore` (same overlap
  predicates as MongoDB; query-log accounting).
- `mongo_store.py` — `MongoStore` (PyMongo collections, indexes, atomic
  head publication, CAS fencing).
- `service.py` — `DailyReportService`: ingestion, full/scoped/incremental
  recompute, signing, atomic publish, reopen.
- `scenario.py` — the canonical two-day DST + cross-day correction + late-old
  supplement narrative with 20 executable checks.
- `bench.py` — 300k-segment scale and equivalence benchmark.
- `cli.py` / `__main__.py` — `python -m daily_report scenario|bench|all`.

## Quick start

```python
from datetime import date
from daily_report import DailyReportService, MemoryStore

service = DailyReportService(MemoryStore())
service.register_device("dev-7", timezone="America/New_York", anchor_hour=8)
service.add_segments([
    {"segment_id": "s1", "device_id": "dev-7",
     "start": "2026-11-01T05:00:00Z", "end": "2026-11-01T06:00:00Z"},
    # ...
])
grid = service.recompute_full(dates=[date(2026, 10, 31), date(2026, 11, 1)])
version = service.sign_grid(grid.cells, signer="dispatcher",
                            revision_id="crossday-rev-1")

# Any signed version can be reopened independently:
draft = service.reopen_version(version.version_id)

# Incremental path after one new small segment:
new_segment = service.add_segment(...)
result = service.incremental_for_segment(new_segment, base=version)
full = service.recompute_full(...)
from daily_report import grids_cell_equal
assert grids_cell_equal(result.cells, full.cells)[0]
```

MongoDB:

```python
from daily_report import DailyReportService
from daily_report.mongo_store import MongoStore

store = MongoStore(uri="mongodb://localhost:27017", db_name="daily_report")
service = DailyReportService(store)
```

Collections: `device_configs`, `measurement_segments`, `downtime_records`,
`corrections`, `report_versions` (accounts embedded, immutable),
`report_heads` (single `current` pointer), `report_drafts`.

## Commands and tests

```sh
# Narrative acceptance (20 checks, in-memory, no server needed)
.venv/bin/python -m daily_report scenario

# 300k scale + <10% re-query + cell-equality benchmark (~50s)
.venv/bin/python -m daily_report bench

# Fast suite (39 tests; mongomock-backed Mongo layer; live-Mongo test skips)
.venv/bin/python -m pytest tests_daily_report -m 'not slow' -q

# Includes the full 300k pytest invariant (~52s)
.venv/bin/python -m pytest tests_daily_report -q
```

With a live MongoDB on `localhost:27017`, `test_mongo_store.py::
test_live_mongo_atomic_crossday_and_incremental` runs automatically.
The CLI also supports `--backend mongomock|mongo --uri ...`.

## Cell contract

Each `DayAccount` reports integer milliseconds (BSON Date precision) plus
second accessors:

- `window_ms` — real length of the local shift window (23/24/25h on DST
  days);
- `covered_ms` — union of effective observation intervals clipped to the
  window;
- `explicit_downtime_ms` — declared downtime not covered by observations;
- `unobserved_ms` — remainder; the three sum exactly to `window_ms`;
- `raw_observation_ms` / `duplicated_ms` — naive sum vs union gap (the
  double-count diagnostic);
- `covered_intervals`, `downtime_intervals`, `unobserved_intervals` — the
  resolved UTC interval lists;
- `basis_fingerprint` — deterministic hash of the resolved cell content.

`grids_cell_equal` compares stable cell dictionaries keyed by
`(device_id, shift_date)` and ignores version metadata, which is the
"逐格一致" (cell-for-cell identical) contract.
