# Plan 7 — monthly regional inbox with real Huey verification

This example implements the monthly "plan 7" operations scenario on top of
Huey's real task/result storage.

## Scenario mapping

| Operations concept | Implementation |
| --- | --- |
| Monthly plan `7` (runs on the 7th) | `PLAN_NUMBER = 7`; every run is a Huey task named `plan7.fetch_region` |
| Month (`2026-11`, `2026-12`) | `RegionRef.month` (`YYYY-MM`) |
| North / South regions | `RegionRef.region` (`north` / `south`) |
| Original north scope / expanded north scope / stable south scope | `RegionRef.scope` (`original` / `expanded` / `standard`) |
| Real task parameters | The deterministic Huey task id `plan7:7:<month>:<region>:<scope>` |
| Receipt intake / verification entry | `Plan7Inbox.receive()` / `Plan7Inbox.verify()`, reading Huey results non-destructively |
| Duty page | `Plan7Inbox.duty_board()` (scope-aware) vs `legacy_name_only_status()` (the buggy plan-name-only view) |
| Current published version | `Plan7Inbox.publish()` / `current_publication()`, rows in the sqlite ledger |
| Continuation / handover | `Plan7Inbox.resume()` — reuses readable verified results, commits only the pending publication |
| Reopen old scopes | `Plan7Inbox.reopen(month, region, scope)` with the same parameters/task id |

The story fixtures are exactly: last month north original = **9** records;
this month north original = a legal empty result (**0**, arriving late);
this month south standard = unchanged and reusable; this month north
expanded = **2** confirmed records.

## Run the self-checking story

```sh
python examples/plan7/run_story.py
```

This builds a durable `SqliteHuey` result store and a sqlite workflow
ledger in a temporary directory, stages the full timeline, performs the
cross-process continuation through a brand-new inbox, reopens both old
scopes, and prints a JSON report with 25 explicit pass/fail checks. It
exits non-zero if any invariant fails.

## CLI

```sh
python -m huey.contrib.plan7 demo --state-dir ./state
python -m huey.contrib.plan7 status  --state-dir ./state --month 2026-12
python -m huey.contrib.plan7 verify  --state-dir ./state --month 2026-12 \
    --region north --scope expanded --expected-count 2
python -m huey.contrib.plan7 reopen  --state-dir ./state --month 2026-11 \
    --region north --scope original
python -m huey.contrib.plan7 resume  --state-dir ./state --month 2026-12
```

`verify` exits `0` when the real Huey result matches and `2` on a
mismatch. The default state directory is `./.plan7-state`
(overridable with `PLAN7_STATE_DIR`).

## Tests

```sh
python -m pytest -q -o addopts= huey/tests/test_plan7_inbox.py
```

The tests use `MemoryHuey(immediate=True)` (real Huey execution and result
storage) plus a durable `SqliteHuey` cross-instance continuation test.
