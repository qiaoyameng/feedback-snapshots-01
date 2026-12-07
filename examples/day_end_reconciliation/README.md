# Day-end partition reconciliation

Two SQLite files receive separate partitions of the same day-end batch. Both are
in WAL mode and keep writing through their own connections: SQLite WAL cannot
commit two files atomically, so a coordinator must never treat "partition A
committed" as evidence that partition B arrived.

This example shows how to make that safe:

- every partition declares the row count it was asked to load in a local
  `batch_manifest` table
- each partition reports `loaded` or `pending` from the rows actually present in
  its own `daily_rows` table
- completed work is written to a per-partition `partition_successes` ledger in
  the same transaction as the data
- recovery reuses a success only when it belongs to the same batch and its row
  signature still matches both the manifest and the surviving rows
- the signature hashes every row value, so replacing a value in place with the
  same row count is still detected as a mismatch
- summarized delivery is blocked until every expected part of that batch is
  `loaded`

Run the demo from the repository root:

```sh
.venv/bin/python examples/day_end_reconciliation/demo.py
```

It writes three views to `views/`, each as JSON plus a short text summary:

| View | Meaning |
| --- | --- |
| `01-start` | Both manifests written, no rows committed, nothing deliverable |
| `02-interrupted` | A committed in WAL; the child exited before B started |
| `03-completed` | Recovery reused A's success and loaded only the missing B |

The per-partition `batch_reconciliation` SQL view exposes `content_status`.
It compares the recorded success signature with the manifest, but cannot
re-hash rows already present. The Python `report_partition()` verdict is the
authoritative check: it hashes the surviving rows and only calls a partition
`loaded` when that content matches the manifest, so an in-place row edit is
caught even when the count is unchanged.

The interrupted child exits with code `99` from inside the controlled
interruption point. Partition A's rows and success survive because its WAL
commit completed; partition B never started, so it remains `pending`.

The `*.db` files under `build/` are disposable demo output.
