# Weighted Reconciliation Board (GSB1109-PERSONAL-62989)

Adds a self-contained, stdlib-only reconciliation engine to the Joblib
checkout: `joblib/reconciliation.py`. It replaces the defective schedule
that directly averages Joblib device fragments with a deterministic,
observation-weighted, versioned and approval-gated reconciliation flow plus
a disk-backed sealed long scroll.

## Contract

For each metric, rows are weighted by their actual observation weight `w`;
missing values (`None`/NaN) are excluded per metric. The two metrics can miss
at different positions inside one fragment.

- Effective observations: count of non-missing values used for each metric;
  the covariance additionally reports the pairwise co-observed count.
- Total weight: `W = Σ w` over the relevant valid set.
- Weighted population mean: `μ = Σ(w·v) / W`.
- Weighted population variance: `σ² = Σ(w·(v−μ)²) / W` (population
  denominator is the total weight, not `W−1`).
- Population covariance on co-observed rows `C` (both metrics present, means
  recomputed on `C`):
  `cov = Σ_C w·(x−μxC)·(y−μyC) / W_C`.
- Reconciled values are rounded in their original units to three decimal
  places with banker's rounding (`decimal.ROUND_HALF_EVEN`). The signed
  covariance is never clamped.

Moments are accumulated with `Decimal` at 60-digit precision and fragment
summaries are merged in canonical fragment-id order, so results are identical
for every fragment completion/arrival permutation and every slice of a
version. Each report carries `input_digest` and `moments_digest` (sha256 of
canonical JSON) for verifiability.

## Quick start

```sh
.venv/bin/python -m pytest joblib/test/test_reconciliation.py -q
.venv/bin/python reconciliation_demo.py
```

## One-shot reconciliation

```python
from joblib.reconciliation import reconcile_fragments, reconcile_rows

rows = [
    {"x": 1, "y": 10, "weight": 1},
    {"x": 3, "y": None, "weight": 2},   # y missing at this position
    {"x": None, "y": 20, "weight": 1},  # x missing at this position
    {"x": 5, "y": 30, "weight": 10},    # high-weight observation
]
report = reconcile_rows(rows, version_id="v1")
print(report.to_json())          # 3-decimal banker-rounded ledger view
print(report.first_metric.mean)  # full-precision float for programmatic use
print(report.coobservation.population_covariance)

fragments = [
    {"fragment_id": "DEV-A", "device": "a", "rows": rows[:3]},
    {"fragment_id": "SEG-HIGH", "device": "legacy", "rows": rows[3:]},
]
report = reconcile_fragments(fragments)          # canonical order, no order bias
report = reconcile_fragments(fragments, n_jobs=2, backend="threading")  # Joblib
```

Tuple rows `(x, y, weight)` / `(x, y)` and `Observation`/`Fragment` objects
are accepted; mapping keys `x/y`, `metric_a/metric_b`, `a/b`, `指标x/指标y`,
`权重/观测权重` and common id/rows aliases are recognized.

Small functional helpers: `weighted_mean(values, weights)`,
`weighted_population_variance(values, weights)`,
`weighted_population_covariance(xs, ys, weights)` (pairwise complete).
`reconcile(data)` auto-detects rows vs fragments.

## Versioned correction with dual approval

```python
from joblib.reconciliation import ShiftReconciliationBoard

board = ShiftReconciliationBoard()
v1 = board.publish_baseline(fragments, version_id="v1")  # already confirmed

# The two correction legs may arrive in either order.
board.receive_addition("CORR-1", new_fragment)                 # new segment first
board.receive_retraction("CORR-1", "SEG-HIGH")                 # high-weight old segment

board.correction_status("CORR-1")          # blockers / per-leg approval state
try:
    board.release_correction("CORR-1")     # raises ReleaseBlockedError
except Exception:
    pass

board.grant_approval("CORR-1", "retraction", approver="sheet-R1")
board.grant_approval("CORR-1", "addition", approver="sheet-A2")
# or: board.grant_both_approvals("CORR-1", ("sheet-R1", "sheet-A2"))

v2 = board.release_correction("CORR-1")    # only now is the new version released
board.get_version("v1").report             # confirmed v1 stays immutable/queryable
board.list_version_ids()                   # ["v1", "v2"]
board.slice_current(devices=["a"])         # same version, device slice
board.slice_version("v1", fragment_ids=["DEV-A"])
```

Releasing an already released correction is idempotent; duplicate event ids
are deduplicated. A retraction of a segment absent from the confirmed
version raises `UnknownSegmentError`.

## Sealed long scroll

```python
from joblib.reconciliation import ScrollArchive

scroll = ScrollArchive("/path/to/scroll")
scroll.append_rows("SEG-1", row_iterable, device="dev-a")  # streams, O(1) summary
scroll.append_rows("SEG-2", more_rows)
scroll.stats(up_to_seq=1)                  # query the sealed prefix before later data
scroll.stats(segment_ids=["SEG-2"])        # or selected sealed ranges
page = scroll.read_page(limit=100)         # cursor pagination over archived lines
list(scroll.iter_records())
ScrollArchive.open("/path/to/scroll").stats()   # reopen from index.jsonl
all(item["ok"] for item in scroll.verify_digests())
```

Each segment is written as JSONL under `segments/` with a sha256 and a
compact manifest in `index.jsonl`; range stats merge only the stored
`MomentSummary` objects, so archiving 100,000 closed records grows disk
volume while resident old text stays bounded (the bundled test measures
tracemalloc peak at ~0.04 MiB for a 100k streaming append).

## Files

- `joblib/reconciliation.py` — engine, board and scroll (stdlib only; Joblib
  parallel is optional).
- `joblib/test/test_reconciliation.py` — 39 tests with hand-computed values,
  banker ties, trillion-scale stability, reversed arrivals, gate/history,
  slices, scroll persistence/pagination and the 100k memory bound.
- `reconciliation_demo.py` — end-to-end scenario mirroring the prompt
  (high-weight trillion-scale legacy segment, approved correction arriving
  reversed, dual approval, version history, permutation invariance, scroll).
