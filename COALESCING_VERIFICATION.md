# Safe Coalescing of Consecutive Alembic/SQLite Table Copies

This directory adds a contract-aware migration-history coalescer and an
observable equivalence verifier for the class of generator-emitted Alembic
SQLite changes that produce **two consecutive full-table copies** on upgrade
(and the same on downgrade).

It is a standalone toolkit built on the *public* Alembic operations API; it
does not modify `alembic/` internals.  Every migration under test is a real
Alembic script package executed by real Alembic (`alembic.command` in-process
or the `python -m alembic` CLI in a fresh subprocess).

## The mechanism

A SQLite `op.batch_alter_table(...)` block with `recreate="always"` (or when
Alembic decides a recreate is required) performs one copy-and-move cycle in
`alembic/operations/batch.py` (`ApplyBatchImpl._create`):

1. `CREATE TABLE _alembic_tmp_<t> (<new schema>)`
2. `INSERT INTO _alembic_tmp_<t> (<cols>) SELECT <transfer exprs> FROM <t>` — **one real full-table copy**
3. `DROP TABLE <t>`
4. `ALTER TABLE _alembic_tmp_<t> RENAME TO <t>`
5. recreate indexes

Two consecutive generator-emitted batch blocks for the same table therefore
perform two such cycles — two full copies of every row and two rounds of disk
writes.  Merging the inner operation lines of *observationally inert*
adjacent steps into a single batch context reduces this to one cycle.  A blind
textual merge is unsafe when the intermediate state enforces a different
constraint/default/read behaviour: it silently removes the transition at
which a write is expected to fail.

## What the verifier proves

`coalesce_verify.py` runs five cases and writes
`coalesce_reports/verification-report.json` (plus `.coalesce_run/report.json`):

- **C1 `safe_type_default_pair`** — a generator pair (type-spelling
  normalization `VARCHAR(255)`→`TEXT`, then default re-assertion
  `NOT NULL DEFAULT ''`) whose intermediate `S1` and final `S2` are
  observationally identical (only `DEFAULT ('')` vs `DEFAULT ''` spelling
  differs; normalized defaults and write-probe reads match).  The gate merges
  the pair: legacy history = **2 copies**, coalesced = **1 copy**; final
  schema, SHA-256 row fingerprint (small tables), aggregate checksums,
  canonical queries and every independent-connection probe match; downgrade
  shows the same 2→1 reduction and returns to the baseline structure/data.
  27 checks.
- **C2 `diff_check_domain_pair`** — column phase rebuilds while carrying the
  named CHECK `ck_events_status CHECK (status IN ('new','active'))`; the
  constraint phase expands it to include `'archived'`.  At the original
  intermediate transition an independent connection writing
  `status='archived'` fails with `CHECK constraint failed: ck_events_status`;
  at the final state the same write succeeds and reads back `archived`.  The
  gate detects the `check_constraints` + `write_probes` delta and **keeps the
  split**; the coalesced history reproduces every checkpoint of the legacy
  history (53 checks, including downgrade restoring the old failing domain).
  A third **naive** one-block history is the negative control: it reaches the
  same final state as legacy but its merged endpoint accepts the
  `archived` write — the harness explicitly records
  `naive_shortcut_skips_required_mid_failure`.
- **C3 `failing_rebuild_rollback`** — a tightening CHECK (`state IN ('a')`)
  copied over existing `'b'` rows fails inside the copy `INSERT`.  The
  migration errors, `alembic_version` stays at `0001`, the original table and
  old CHECK and all rows survive, the copy has no committed partial rows, and
  restart-style stale-temp reconciliation clears the leftover empty
  `_alembic_tmp_items` (a known pysqlite/transaction interaction: the temp
  `CREATE` autocommits while the cleanup `DROP` rides the rolled-back copy
  transaction).  Independent connections still enforce the old CHECK. 9 checks.
- **C4 `restart_retry_reopen`** — fresh `python -m alembic` subprocesses drive
  phase-1 upgrade → `current` restart → `upgrade head` retry → stepwise
  downgrade → downgrade to the baseline revision; after each reopen the data
  counts/checksums, the recorded old queries, the probe contract and the
  reverse structure are re-validated.  A separate hard-crash test spawns
  `python -m migration_coalescer.recovery crash-sim` (leaves
  `tasks` + `_alembic_tmp_tasks` with all copied rows), runs the recovery
  command in a fresh process, retries `alembic upgrade head` (one copy),
  verifies data/queries match the pre-crash snapshot, then downgrades and
  confirms `VARCHAR(100)` is restored. 17 checks.
- **C5 `million_row_write_economy`** — 1,000,000 deterministic rows with
  ~200-byte payloads in the C1 scenario.  Copy counts come from the SQLite
  statement trace; actual disk writes are measured as WAL frame bytes with
  `PRAGMA wal_autocheckpoint=0` (each modified page is appended as a
  4096-byte page + 24-byte frame header while the migration connection is
  open).  Observed on the baseline environment (Python 3.12.13, SQLite
  3.53.1, SQLAlchemy 2.1.9, Alembic 1.20.2, macOS arm64):

  | history | real copies | WAL bytes written | frames |
  |---|---:|---:|---:|
  | legacy (two consecutive copies) | 2 | 516,866,392 (~493 MiB) | 125,453 |
  | coalesced (one merged copy) | 1 | 258,431,152 (~246 MiB) | 62,726 |

  **write ratio = 0.5000 < 0.75** (the required three-quarters ceiling); the
  two final databases have identical aggregate checksums.  4 checks.

All 110 checks pass in the archived run
(`coalesce_reports/verification-report.json`, `coalesce_reports/run.log`;
the report embeds every check detail, probe outcome and dimension diff).

## Run it

Use the repository virtualenv from `.feedback/README.md`:

```sh
.venv/bin/python coalesce_verify.py                 # full suite incl. 1M rows
.venv/bin/python coalesce_verify.py --no-benchmark   # C1-C4 functional only (~seconds)
.venv/bin/python coalesce_verify.py --rows 50000    # smaller scale threshold run
.venv/bin/python coalesce_verify.py --json           # probe-style case list on stdout
```

Exit code is `0` only when every case passes.  Useful flags:
`--functional-rows`, `--ratio-threshold` (default `0.75`), `--workdir`,
`--report`.

Executable tests (no pytest required):

```sh
.venv/bin/python tests/test_sqlite_coalescer.py
# or, if pytest is available:
.venv/bin/python -m pytest tests/test_sqlite_coalescer.py
```

## Programmatic API

```python
from pathlib import Path
from migration_coalescer import (
    build_scenario,            # via migration_coalescer.contracts
    capture_snapshot, compare_snapshots, decide_boundary, plan_groups,
    render_history, run_verification,
)

scenario = build_scenario("diff_check_domain_pair")
legacy = render_history(Path("out/legacy"), scenario, Path("out/l.db"), tag="leg")
# ...run legacy stages with migration_coalescer.runner.upgrade_inproc and
#    capture_snapshot(db, scenario.table, queries=..., probes=..., checksum_sql=...)
decision = decide_boundary(snap_after_step1, snap_after_step2)
groups = plan_groups(len(scenario.steps), [decision])  # [[0,1]] or [[0],[1]]
coalesced = render_history(Path("out/coalesced"), scenario, Path("out/c.db"),
                           tag="coa", groups=groups)
```

Key modules:

- `migration_coalescer/contracts.py` — scenario/probe/expectation model and
  the four canonical generator scenarios.
- `migration_coalescer/observe.py` — SQLite catalog readback
  (`PRAGMA table_info/index_list/foreign_key_list`, `sqlite_master` CHECK
  parsing), canonical query fingerprints, independent-connection rolled-back
  write probes, snapshot diffing and contract expectation checks.
- `migration_coalescer/coalesce.py` — the safety gate and greedy group planner.
- `migration_coalescer/render.py` — renders ordinary Alembic projects
  (`alembic.ini`, `env.py` with trace/meter hooks, `versions/*.py`); a group
  shares one batch context.
- `migration_coalescer/runner.py` — in-process `alembic.command` and fresh
  CLI subprocess runs, trace copy counting, WAL meter reading, seeding.
- `migration_coalescer/benchmark.py` — the scale write-economy measurement.
- `migration_coalescer/recovery.py` — crash simulator and stale-temp recovery
  (`python -m migration_coalescer.recovery`).
- `migration_coalescer/verify.py` — the C1–C5 orchestration and JSON report.
- `coalesce_verify.py` — root CLI wrapper.

## Reproducing an independent probe

A reviewer can either execute `coalesce_verify.py` and assert on
`coalesce_reports/verification-report.json` (`cases[*].status == "passed"`,
C5 `metrics.write_ratio < 0.75`), or drive the API directly.  Every runtime
artifact (generated Alembic trees, traces, meters, small databases) is kept
under `.coalesce_run/`; the two 1M-row benchmark databases (~513 MB each) may
be deleted after the run without affecting the archived report, and the full
command regenerates them.
