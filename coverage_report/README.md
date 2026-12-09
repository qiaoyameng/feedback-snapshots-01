# Coverage daily report

This is a Datasette report for a coverage daily whose channels change numbers.

## What it does

- Stores the signed ledger: identities, numbers, confirmations, migration
tickets and reviewed service accounts.
- Materialises every report edition from that ledger. An edition can only use
confirmations and tickets signed on or before its issue date, so reopening an
old edition cannot inherit a later ticket.
- Publishes one row per edition, date, scenario and channel. A channel with
several valid numbers still occupies one denominator and at most one numerator.
- Keeps `Q` separate from `L` even when `Q`'s display name equals `L`'s current
number `P`.
- Timestamps both sides of a change: when a confirmation became effective, when
it was signed, when a ticket became effective, and when it was signed.
- Routes unconfirmed identities and ticket conflicts into a review queue. When
a candidate could change coverage, it reports separate lower and upper bounds.
- Keeps conflicting tickets as explicit scenarios with exact numerator and
denominator pairs, rather than silently picking one.

## Sample ledger

`sample.json` is the walk-through from the request:

| Event | Detail |
|---|---|
| legacy | `L` has its own attribution for 2026-11-01..09 |
| first renumbering | `L` → `N`, effective 2026-11-10 |
| second renumbering | `N` → `P`, effective 2026-11-16 |
| same day | `L` and `P` both have approved accounts on 11-16 and 11-20; `L` contributes one covered channel |
| collision | `Q` has display name `P` but its own number and identity |
| late ticket | re-signed `L`→`N` and a supplemental `N`→`Q`, both signed 11-25 |
| candidate | `XK` is unconfirmed but has an approved account on 11-20 |

The current edition exposes two feasible readings:

- `base`: the original signatures are retained. `Q` stays uncovered on 11-16
and 11-20.
- `supplemental`: the later pair is true. `N` reaches `Q`, so `Q` becomes
covered on 11-16 and 11-20 while `L`/`P` keeps its own coverage.

Only the `Q` channel and those two dates change between the two readings.

## Run it

```sh
.venv/bin/python coverage_report/build.py --output coverage_report/coverage.sqlite3
.venv/bin/datasette -c coverage_report/datasette.yaml \
  --plugins-dir coverage_report/plugins
```

Or simply:

```sh
coverage_report/run.sh
```

## Useful pages

- `/coverage/totals` — exact totals per edition, scenario and date.
- `/coverage/daily` — per-channel coverage; filter by edition or date.
- `/coverage/bounds` — confirmed totals plus reviewable lower/upper bounds.
- `/coverage/review_queue` — unconfirmed identities and ticket conflicts.
- `/coverage/confirmation_timeline` — signature and effective dates.
- `/coverage/ticket_timeline` — ticket signature and effective dates.
- `/coverage/number_history` — every legacy, temporary and current number.
- `/coverage/scenario_changes` — exact per-channel differences.
- `/coverage/scenario_total_changes` — exact day-level differences.
- `/coverage/edition_impact` — which channels and dates changed between editions
  or between the current edition's competing scenarios.
- `/coverage/edition_summary` — edition totals and movement.

## Tests

```sh
.venv/bin/python -m pytest -q -o addopts= coverage_report/tests/test_coverage_report.py --asyncio-mode=auto
```
