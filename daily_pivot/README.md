# Daily region / expense-type pivot

`daily_pivot` issues one versioned pivot report per report date.  Every
confirmed entry contributes to exactly one region and one expense type.  The
engine keeps the last issued version readable while a new one is being
computed, and it only recomputes metrics whose inputs actually changed (plus
metrics whose local Joblib cache went missing).

## Core rules

- **Confirmed version wins.**  `Transaction.revision` orders confirmations
for a store entry.  A late copy of an older revision is recorded as ignored
and never restores the old amount.
- **Empty is not zero.**  A metric with no transaction is `empty`.  A metric
whose transactions cancel each other is `offset_to_zero`.  Both have an
amount of `0.00` but different states.
- **Delta traces both sides.**  `delta["moved_out"]` and
`delta["moved_in"]` show the entry that left its old cell and the one that
entered the new cell.  `delta["cells"]` and `delta["subtotals"]` show the
before/after subtotal changes for each side.
- **Incremental scope.**  A correction marks only the touched cells and the
region/expense-type subtotals that aggregate them as affected.  Untouched
metrics on other pivot branches reuse their healthy cache and start no task.
- **Repair is not a business delta.**  If an untouched metric's local cache is
missing, its value is rebuilt from raw transactions and reported under
`delta["cache_repairs"]` with `business_delta: false`.
- **Atomic publication.**  Versions are written to a staging directory and
renamed into place.  A failed recomputation raises `PublishFailure`, leaves
the previous version current, and records the failed attempt for diagnosis.

## Usage

```python
from decimal import Decimal
from daily_pivot import ReportEngine, Transaction

engine = ReportEngine("/data/pivots", n_jobs=2, backend="loky")

engine.publish("2026-12-10", transactions=[
    Transaction("1", 1, "north", "transport", Decimal("40"), store_id="s1"),
    Transaction("R1", 1, "north", "transport", Decimal("-10"),
                store_id="s1", kind="reversal"),
])

result = engine.publish("2026-12-10", [
    Transaction("1", 2, "south", "packaging", Decimal("35"), store_id="s1"),
])

# Current and previous versions remain readable.
print(result.value("cell:north/transport"))   # -10.00
print(engine.store.load("2026-12-10-v1").value("cell:south/packaging"))

# Everything issued is persisted under the report root.
print(result.delta["moved_out"], result.delta["moved_in"])
print(result.delta["cache_repairs"])
print(result.scope["recomputed_metrics"], result.scope["cache_hit_metrics"])
print(result.cache_report)
```

An explicit report grid makes empty cells visible even when no transaction
mentions them:

```python
engine.publish(
    "2026-12-10",
    transactions=ledger,
    grid={"regions": ["north", "south"], "expense_types": ["transport", "packaging"]},
)
```

## Layout

```text
<root>/
  versions/<report_date>-v<number>/manifest.json
  versions/<report_date>-v<number>/metrics/<slug>.json
  versions/<report_date>-v<number>/scope.json
  versions/<report_date>-v<number>/cache_report.json
  versions/<report_date>-v<number>/delta.json
  current/<report_date>.json
  attempts/<failed-attempt>/failure.json
  joblib_cache/
```

Each metric value lives in its own JSON file, so a caller can retrieve one
cell or subtotal independently of the rest of the report.

## Tests

```sh
.venv/bin/python -m pytest -q daily_pivot/tests
```
