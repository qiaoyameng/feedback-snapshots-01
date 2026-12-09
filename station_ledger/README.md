# Station-history delivery ledger

This package records the migration of delivery reports from accounting by
station **name** to accounting by a **historical station**.  It is delivered
as real Alembic revisions plus the runtime helpers that the data revisions,
the backfill runner and the two generations of report readers share.

Everything runs against SQLite, needs no network, and is exercised by a
43-test suite and a self-checking demo.

## Why a name is not an identity

The retired write side stored only a station name on each fact:

```
delivery_fact(report_id, occurred_at, station_name, quantity)
```

Two stations can legitimately carry the same name while their
`station_name_history` intervals overlap, and a station that takes a name
over later can inherit every historical fact that was ever filed under that
name.  The original migration defect was to attach historical facts to the
station that **currently** holds the name.  The ledger never does that: the
current name is not consulted when resolving a fact.

## Schema

The base schema (`0001_original`) is the retired name-only shape.  The
history revision (`0002_history`) adds the identity and evidence needed to
resolve facts by date:

| Table | Purpose |
| --- | --- |
| `station` | current station and its current name |
| `station_name_history` | name intervals: which station held a name when |
| `correction` | late handover / interval corrections, with an applied flag |
| `delivery_fact` | business facts, plus `origin` and `new_station_id` |
| `station_binding` | one row per fact: the resolved station or a pending state |
| `binding_issue` | append-only record of the selection a report was issued with |
| `backfill_run` | journal for resumable, batched backfills |

`delivery_fact.origin` distinguishes the retired writer (`legacy`, name only)
from the current writer (`new`, which knows the historical station).

## Revisions

| Revision | Role |
| --- | --- |
| `0001_original` | retired name-only schema |
| `0002_history` | station identity, name history, corrections, bindings, journal |
| `0003_backfill` | data migration: resolve every legacy fact, journal + commit per batch |
| `0004_corrections` | data migration: apply unapplied corrections, re-issue open reports |
| `0005_replay` | data migration: replay issued selections for signed reports |

The data migrations commit their own batches (see `migrations/env.py`), which
is what lets a long backfill be resumed after an interruption.

## Resolution rules

A fact `(name, occurred_at)` resolves in this order, in `resolver.py`:

1. An **applied correction** covering the date is decisive.  Exactly one
   station named by the corrections means bound; disagreeing corrections
   mean `ambiguous`.
2. Otherwise the **name-history intervals** decide.  Exactly one distinct
   station means bound; none means `no_evidence`; more than one means
   `ambiguous`.

Only bound facts are provable.  `no_evidence` and `ambiguous` facts are left
for review and are shown as *pending* by the readers -- never guessed.

## Backfill guarantees

`backfill.run` / `backfill_segment` / `resume_run` provide:

- **Only provable facts bind.**  The pending states above are written
  explicitly.
- **Idempotence.**  Re-running a range produces identical bindings.
- **Resumability.**  Each batch commits with its cursor (`last_fact_id`) in
  `backfill_run`; `resume_run` continues from there, and the whole run is
  deterministic, so an interrupted-then-resumed run equals an uninterrupted
  one.
- **Bounded reads.**  Segment runs walk the `(occurred_at, id)` index, so a
  correction over one interval reads only that interval (see below).

## Corrections and signed reports

`corrections.apply_correction` applies a recorded correction:

- backfills **only** the correction's interval;
- re-issues the station selection of every **open** (unsigned) report it
  touches and bumps the report's `selection_version`;
- leaves **signed** reports untouched -- their issued selection in
  `binding_issue` is the record of what was signed.

`corrections.replay_issued` (run by `0005_replay`) restores bindings from
`binding_issue` for **signed** reports only.  Open reports are re-read from
the fresh backfill, so a stale provisional issue never overrides a later
correction.

## Readers

Two generations read the same reports (`readers.py`):

- `LegacyReader` groups by the name stamped on the fact (the old behaviour);
- `HistoricalReader` groups by the resolved historical station, falling back
  to a pending bucket for unsettled facts.  For a signed report it reads the
  exact selection that was signed from `binding_issue`.

Both readers account for the same total quantity, so the old report stays
readable and the new one never loses or invents delivered quantity.

## Rollback and replay

`schema` downgrades never drop `binding_issue`, and a downgrade to the base
schema also keeps it.  Re-upgrading runs the backfill and then replays the
issued selections, so a report signed before the rollback reads the same
station for the same fact afterwards.  This holds for repeated cycles.

## How to verify the delivery

```sh
# the whole suite (SQLAlchemy 2.x, local Alembic source)
PYTHONPATH=. PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
    python -m pytest station_ledger/tests/ -p no:cacheprovider

# the self-checking demo: migrations, corrections, sign, interrupt/resume,
# rollback/replay, and the 200k read-volume measurement
PYTHONPATH=. python -m station_ledger.demo
```

Requirement coverage:

| Requirement | Where it is proven |
| --- | --- |
| reopen history knowing only the name | `0003_backfill`, `resolver.py`, `test_backfill.py` |
| a handover makes an ambiguous segment unique | `test_corrections.py::test_handover_...` |
| one correction changes only its range | `test_corrections.py::test_interval_...` |
| two generations of readers agree | `test_readers.py`, `test_cross_reader.py` |
| only provable facts bind, the rest stay for review | `test_resolver.py`, `test_backfill.py`, `test_corrections.py` |
| old reports remain readable | `test_readers.py` |
| rollback then replay of signed choices | `test_rollback.py` |
| segment correction reads < 10% of a rebuild on 200k facts | `test_read_volume_and_writers.py`, demo |
| no settled record reads two stations around interrupt/resume | `test_cross_reader.py`, `test_backfill.py` |

## Running against a file database (CLI)

```sh
PYTHONPATH=. python -m station_ledger.cli --database ledger.db seed --reports 24
PYTHONPATH=. python -m station_ledger.cli --database ledger.db upgrade
PYTHONPATH=. python -m station_ledger.cli --database ledger.db verify
```

`verify` exits non-zero if any bound fact carries two stations or if any
binding is justified only by the current station name.
