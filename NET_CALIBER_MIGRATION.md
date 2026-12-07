# Locked-history net-value caliber migration

This directory contains a self-contained solution for the
`GSB1109-PERSONAL-62852` scenario: migrating a SQLite ledger from the old
net caliber `qty * rate` to the new caliber `qty * (rate - 1)` while keeping
the pre-migration historical net values locked, supporting rollback, and
staying correct across repeated forward/back switches.

## Run it

From the repository root, using the project virtualenv (see
`.feedback/README.md`):

```sh
.venv/bin/python net_caliber_migration.py            # writes ./net_caliber.db
.venv/bin/python solution.py --db /tmp/scenario.db   # same entry via solution.py
.venv/bin/python -m pytest tests/test_net_caliber_migration.py -q -o addopts=
```

The script boots the legacy database itself (`accounts` parent table plus
`holdings` with the `account_id` foreign key and legacy row 1 = qty 2,
rate 10, saved net 20), then walks every phase of the task and asserts all
figures. The latest run reports `49/49 checks passed` and exits 0.

## Schema and state machine

The structural migration always goes through sqlite-utils' table-migration
entry point, `Database.table("holdings").transform(...)` (the same engine as
`sqlite-utils transform`). Every switch is wrapped in `Database.atomic()`,
and `transform` is transactional itself, so a failure rolls the whole
rebuild back.

`holdings` columns:

- `id` — historical primary key, preserved by every rebuild (rows 1 and 2).
- `account_id` — foreign key to `accounts(id)`, preserved and checked with
  `PRAGMA foreign_key_check` after every switch.
- `qty`, `rate` — inputs; rollback never touches them (row 1 keeps qty 4
  after its post-migration edit; row 2 keeps qty 3).
- `locked_net` — write-once snapshot of the pre-migration saved net. Row 1
  is snapshotted to `20` on the first forward switch; rows born after the
  switch (row 2) stay `NULL`. It is copied verbatim by every later
  `transform` and is never recomputed from display values.
- `net` — the active caliber's current net:
  - v2 (forward state): a SQLite virtual generated column
    `GENERATED ALWAYS AS (qty * (rate - 1))`, so row 2 (3, 10) reads `27`
    and row 1 after `qty = 4` reads `36` automatically.
  - v1 (rolled-back state): a plain materialized column set to
    `COALESCE(locked_net, qty * rate)`, so old records keep their locked net
    (row 1 → `20`, even with qty 4) while new records are re-read with the
    old expression (row 2 → `3 * 10 = 30`).

`caliber_meta` stores the active state (`v2_new_caliber` /
`v1_rolled_back`) and the provenance list `locked_ids = [1]`.

## Why re-forward cannot poison history

During rollback the old-report value for row 2 (`30`) is only a computed
display value; it is materialized into the plain `net` column while
`locked_net` stays `NULL`. Re-switching forward runs
`transform(drop={"net"})` to discard that display column and recreates `net`
as the v2 generated column derived from the preserved `qty`/`rate`
(row 2 → `27`). The lock column is rebuilt unchanged, so the rollback-era
`30` can never be copied into `locked_net`. Repeating the forward switch
when already in v2 is a no-op that only refreshes meta state.

## Failure atomicity

The rollback phase accepts `inject_write_failure=True`, which issues a
duplicate-id insert inside the rollback transaction after the rebuild. The
`IntegrityError` aborts the `atomic()` block and rolls back the entire
rollback. A fresh connection (an independent old reader) then observes exactly
one `holdings` table, no `holdings_new_*` leftovers, the intact v2 generated
`net`, `locked_net = 20` for row 1 / `NULL` for row 2, and the unchanged
foreign key. A subsequent plain rollback commits the legacy report shape.

## Verification coverage

`tests/test_net_caliber_migration.py` encodes the prompt's numbers and the
edge cases: seed values, forward locking and generated-caliber math,
failure recovery from a reopened file connection, successful rollback
readings (`20` / `30`), durability across connections, idempotent re-forward
without lock poisoning, the end-to-end 49-check run, and the `solution.py`
CLI subprocess. The seeded transaction suite `tests/test_atomic.py` (29
tests) also stays green.
