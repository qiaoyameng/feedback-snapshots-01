# Scope audit

`scope_audit` audits joblib shards with three **separate** denominators:

| scope | identity | what one entry means |
|---|---|---|
| planned | `(group, sample)` from `plan.json` | a scheduled sample |
| measured | `(source_version, measurement_id)` | one physical measurement |
| release | sample explicitly decided by a signed license/approval | one release-denominator slot |

Re-submitting the same physical measurement -- in the same shard, another
shard, or a byte-identical resend -- never widens the measured scope.  A
rejected plate and an unmeasured sample never enter the release denominator;
an approved-but-unqualified sample does.  Withdrawn tickets stay readable as
history but are not release candidates.

Every license version produces an immutable report.  Later versions reuse
rows from their parent for groups whose license decisions did not change, so
a one-group license edit does not recompute unrelated groups.  The parallel
recompute path is available through `--n-jobs`/`--backend`; issued report
bytes do not depend on that setting.

## Input layout

```
input/
  plan.json                 # planned samples
  shards/*.joblib           # one sealed joblib payload per shard
  licenses/v1.json ...      # signed decisions, one file per version
  corrections/*.json        # optional authoritative value corrections
```

A shard payload is either a list of measurement records or a dict with
`shard_id`, `source_version`, `seal`, and `records`.  Minimum record shape:

```json
{"measurement_id": "M-1", "value": 10, "group_id": "B", "sample_id": "1",
 "unit": "ms", "submitted_at": "..."}
```

Bare joblib shards from the sample dataset (plain `records` with only
`measurement_id`, `value`, `source_version`, `unit`, `submitted_at`) are also
accepted; their measured scope still collapses duplicates correctly.

A license file is either one object or a list of objects:

```json
{
  "version": "v2",
  "parent_version": "v1",
  "source_version": "v1",
  "issued_at": "...",
  "decisions": [
    {"ticket_id": "T-A", "group_id": "A", "sample_id": "1",
     "measurement_id": "M-A1", "status": "rejected"},
    {"ticket_id": "T-B2", "group_id": "B", "sample_id": "2",
     "measurement_id": "M-B2", "status": "approved", "qualified": true},
    {"ticket_id": "T-B3", "group_id": "B", "sample_id": "3",
     "measurement_id": "M-B3", "status": "approved", "qualified": false},
    {"ticket_id": "T2", "group_id": "B", "sample_id": "2",
     "status": "withdrawn", "withdraws": "T2", "issued_at": "..."}
  ]
}
```

* `status`: `approved`, `rejected`, or `withdrawn`.
* `qualified`: whether an approval satisfies the release criterion.
* A decision without `sample_id` and with `status: "rejected"` rejects the
  whole group and contributes `0` to the denominator.
* A decision only takes effect if the sample has a real measurement; tickets
  alone cannot create release slots.
* A withdrawal takes its sample out of the release denominator but keeps the
  row, the value and the adopted ticket readable.
* A correction is only used when its `source_version` and `measurement_id`
  match a real measurement.

## Commands

```sh
python -m scope_audit run --input input --output out
python -m scope_audit scopes --output out --version v2
python -m scope_audit lookup --output out --version v2 --sample B/2
python -m scope_audit lookup --output out --version v1 --measurement M-B2
python -m scope_audit lookup --output out --version v1 --value-key 10
```

`run` writes:

```
out/
  state/audit.sqlite3          # append-only versions, rows, measurements
  export/v1/report_v1.json     # signed bytes
  export/v1/roster_v1.jsonl    # one row per audited sample
  export/v1/roster_v1.csv
  export/v1/measurements.jsonl
  export/v1/planned_samples.jsonl
  export/v1/coverage.json      # scopes + per-run effort (not signed)
  export/v1/verify_v1.json
  export/v2/...
  manifest.json                # every version with its denominator/ratio
```

`report_<v>.json` contains `scopes.planned`, `scopes.measured`, and
`scopes.release` (`denominator`, `qualified`, `ratio`, `withdrawn`).
`coverage.json` carries `effort` with `computed_groups`, `reused_groups`,
`computed_rows`, `reused_rows`, and the backend actually used.  Effort is
deliberately outside the signed payload: changing `--n-jobs` or `--backend`
cannot change issued bytes.

## Tests

```sh
python -m pytest -q scope_audit/tests
```
