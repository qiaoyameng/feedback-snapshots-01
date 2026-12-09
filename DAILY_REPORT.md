# Daily report solution — GSB1109-PERSONAL-62954

This workspace is the PyMongo repository, but the task is the
device-measurement **daily coverage report** described in the question
brief.  The complete solution lives in the self-contained package
[`daily_report/`](daily_report/README.md) with its test suite in
[`tests_daily_report/`](tests_daily_report/).

## What it implements

- **DST-safe shift days** — local shift windows (default 08:00 anchor, so a
  crossing-midnight night shift stays in one account) computed from aware
  UTC instants via `zoneinfo`; the fall-back repeated wall hour maps to two
  disjoint real intervals (`daily_report/timegrid.py`).
- **Coverage / explicit downtime / unobserved** — half-open interval union,
  clipping and a three-way partition whose buckets sum exactly to the window
  (23/24/25 h on DST days); overlaps are deduplicated, never double-summed
  (`daily_report/intervals.py`, `daily_report/resolve.py`).
- **Signed versions with atomic cross-day publication** — each
  `ReportVersion` is an immutable document embedding all day accounts; the
  single `report_heads` pointer flips atomically after the version is fully
  written, so readers can never see two days from different revisions
  (`daily_report/service.py`, `daily_report/mongo_store.py`).
- **Independent reopening** — any signed version opens its own
  `ReportDraft`; re-signing produces a new version without touching history.
- **Late older supplements lose to newer signed records** — corrections are
  resolved by `(authority_at, authority_seq)` oldest-first (never ingestion
  order); stale documents are flagged and cannot move the signed head.
- **Incremental recompute with query accounting** — a new segment only
  re-queries the shift window(s) it intersects; unchanged cells are reused.
  On 300,000 segments the measured re-query is **1,001 / 300,001 ≈ 0.33%**
  (requirement: < 10%) and the incremental grid is cell-for-cell identical
  to a full recompute (`daily_report/bench.py`).

## Run the acceptance checks

```sh
.venv/bin/python -m daily_report scenario   # 20 narrative invariant checks
.venv/bin/python -m daily_report bench      # 300k scale + equivalence (~52s)
.venv/bin/python -m pytest tests_daily_report -q   # 44 passed, 1 live-Mongo skip
```

The Mongo layer is tested offline with `mongomock` (already present in the
workspace `.venv` cache); `tests_daily_report/test_mongo_store.py` also runs
a live integration test automatically when `mongodb://localhost:27017` is
available.  Production usage:

```python
from daily_report import DailyReportService
from daily_report.mongo_store import MongoStore

service = DailyReportService(MongoStore(uri="mongodb://localhost:27017", db_name="daily_report"))
```

See [`daily_report/README.md`](daily_report/README.md) for the full API and
cell contract.
