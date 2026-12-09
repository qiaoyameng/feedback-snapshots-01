# Shift packaging reports

`shift_reports` turns raw line/shift/category job-timeout counts into a
stratified, reproducible report. It is independent of scraping: each input
capture is a count and its receipt time.

## Model

- Every capture belongs to one `line`, `shift`, `category`, and `window`.
  `window` defaults to the shift name; different windows are never pooled.
- A `complete` capture covers its entire window. Several `complete` captures
  for the same key are resolved by latest `received_at`.
- `complete: false` captures are shards. Shards are summed only when no
  complete capture exists; the resulting row is still `partial_window` and
  cannot be published. A late shard never changes a completed window.
- Changeovers are per line. Once line B changes, B stops being a control for
  every later shift. If no unchanged line remains, the shift is reported with
  `no_same_shift_control` instead of a stale comparison.

## Calculation

For a changed line, a comparable row uses only unchanged lines from the *same
shift and category*:

```
treatment rate = timeouts / jobs
control rate   = pooled control timeouts / pooled control jobs
difference_pp  = (treatment rate - control rate) * 100
relative       = (treatment rate - control rate) / control rate
```

A row is `comparable` only when it has a treatment capture, at least one
same-shift control, a complete window, and both sides meet `min_jobs`.
Other rows keep the reference calculation but are marked
`not publishable` with a specific status:

- `missing_treatment_capture`
- `no_same_shift_control`
- `control_capture_missing`
- `partial_window`
- `treatment_below_min_jobs`
- `control_below_min_jobs`

The top-level `composition` view also records each category's job share
inside the same exact window. That is the check for a pooled-rate reversal
(such as normal work improving while the total worsens because urgent volume
grew).

## Expected scenario result

From `examples/shift_reports/scenario.json`:

- Normal, line A's first changed shift: `10/100` vs same-shift control
  `20/100`, difference `-10.0 pp`; publishable.
- Urgent, same shift: `40/80` vs control `5/10`, difference `0.0 pp`; blocked
  as `control_below_min_jobs` (the control has only 10 observations).
- Before the change, both lines were `20/100` normal and `5/10` urgent. These
  baseline rows are reported separately as `complete` and
  `insufficient_observation` respectively.
- Once both lines are changed, the later shifts are explicitly
  `no_same_shift_control` / `missing_treatment_capture` rather than compared
  to stale data.

## CLI

```sh
python -m shift_reports.cli daily \
  --captures examples/shift_reports/scenario.json \
  --schedule examples/shift_reports/scenario.json \
  --release-id preview > report.json

python -m shift_reports.cli save \
  --captures examples/shift_reports/scenario.json \
  --schedule examples/shift_reports/scenario.json \
  --release-id 2026-12-10 \
  --releases-dir releases

python -m shift_reports.cli verify --releases-dir releases 2026-12-10
python -m shift_reports.cli open   --releases-dir releases 2026-12-10
python -m shift_reports.cli export --releases-dir releases \
  --output-dir exports 2026-12-10
```

`--policy` accepts `{"min_jobs": 30, "require_complete_window": true}`.

## Release contents

Each release directory is immutable: `save_release` refuses to overwrite an
existing id. A release contains:

- `release.json` — manifest, input digests, and per-file SHA-256
- `report.json` — full report, including `comparisons`, `baselines`,
  `composition`, `capture_audit`, and `detail_rows`
- `daily.csv` — one row per comparison, keyed by `record_id`
- `detail.csv` — row-level export of every record type
- `raw_captures.json` — every raw capture and whether it was included

`open_release` verifies all file digests before returning anything.
`verify_release` additionally checks that each comparison's calculation and
capture references match its detail row and the raw capture manifest.