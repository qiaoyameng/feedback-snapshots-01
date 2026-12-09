# `fact_table` — rename-aware change-stream fact ledger

A durable, exactly-once fact table for MongoDB ingestion pipelines that run
**two overlapping change listeners** (a collection watch and a database watch)
across a collection rename and the reuse of the old name by a new ingestion
line.

It is pure Python (standard library `sqlite3` only; PyMongo is optional and
used by the adapter in `fact_table.pymongo_adapter`).  The engine is
transport-agnostic: it consumes Mongo-shaped change documents and is fully
testable with the scripted source in `fact_table.sources` — no live MongoDB
server is needed for the acceptance suite.

## The scenario this solves

1. Collection `ingest.raw_events` (old source generation) is watched by a
   collection listener `coll-old` and a database listener `db-watch`.
2. `raw_events` is renamed to `raw_events_v2`.  The collection watch receives
   an `invalidate` event and its resume credential dies; the database watch
   still receives the `rename` event (`ns` → `to`).
3. The old name `raw_events` is reused by a **new** ingestion line.  This is a
   new source lineage/generation (`born_via="name_reuse"`), not a continuation.
4. Both listeners deliver the same original event for a generation (duplicate
   delivery), and the two generations can produce byte-identical records.  A
   content-only table merges them; this table does not.
5. A process exit after an empty batch advanced the stream head
   (`postBatchResumeToken`) but before the tail fact was committed can lose one
   old-instance change when the checkpoint is taken from the stream head.
6. At 120k continuous events, one delayed listener must not stall the other
   path's gap-free ingestion, and recovery from a durable checkpoint must
   re-read far less than a full replay.

## Identity and continuity model

* **Lineage** (`lineages`): one logical ingestion line, stable across renames.
* **Generation** (`generations`): one physical namespace incarnation with
  `born_via` of `initial`, `rename_continuation`, or `name_reuse`, and an
  `ended_reason` (`renamed` / `dropped` / `invalidated`).
* `origin_key` identifies the **underlying source occurrence** independent of
  the delivering watcher: explicit `origin_id`, else the oplog position tuple
  (`clusterTime`/`seq` + operation + namespace + document key), else the resume
  token, else a hash of the raw document.  Payload content is never the key.
* `fact_key = sha256(lineage_id, generation_id, origin_key)` scopes every fact
  to its generation.  The same original event delivered by two watchers maps
  to one `fact_key`; identical content from two generations maps to two.
* **Checkpoint** (`checkpoints`) is the resume token/sequence of the last event
  whose facts, deliveries and lineage transitions were committed in the same
  SQLite transaction.  Empty-batch head tokens are stored separately in
  `stream_heads` as diagnostics and never advance the checkpoint.
* `credential_ranges` records intervals where the only resume evidence is an
  invalidated collection-watch credential (from the last confirmed checkpoint
  to the `invalidate` position), together with the watcher/generation/namespace.

## Quick start

```python
from fact_table import FactTable, ScriptedChangeLog, make_change
from fact_table.runner import WatchRunner, WatchSpec

table = FactTable("./ledger-state")          # directory or .sqlite3 file; None -> :memory:
table.register_watcher("coll-old", kind="collection", db="ingest", coll="raw_events")
table.register_watcher("db-watch", kind="database", db="ingest")

# Feed Mongo-shaped change documents (from pymongo's watch() or a scripted log).
result = table.apply_batch(change_docs, watcher_id="db-watch")
print(result.confirmed, result.duplicates)

# Query the confirmed original facts and the source lineage.
table.facts(coll="raw_events")               # both generations that used this name
table.lineages()                             # lineages with ordered generations
table.checkpoint("db-watch")                 # actual continuation position
table.credential_ranges()                    # invalid-credential-only intervals
table.close()                                # reopen the same path to recover
```

Real PyMongo streams are wrapped by `fact_table.pymongo_adapter.PymongoStream`
(and `AsyncPymongoStream`); the same `WatchRunner`/`AsyncWatchRunner` pump
them.  On `invalidate`, correlate with the `rename` transition from the
database watch and open a new collection watch on `to` with
`start_after=<rename event _id>`, registering it as a new `WatchSpec`.

## Run the executable scenario and tests

```sh
.venv/bin/python -m fact_table.scenario                 # full 120k event narrative + metrics
.venv/bin/python -m fact_table.scenario --quick         # fast smoke run
.venv/bin/python -m pytest factledger_tests test/test_fact_ledger.py -q
```

The scenario CLI prints every acceptance check as `[PASS]`/`[FAIL]`, the
recovery re-read ratio (2.5% at the full scale), throughput and the delayed
dual-path timing, plus a reproduction of the legacy failure modes.

## Layout

- `fact_table/model.py` — normalized `ChangeEvent`, identity/fact keys.
- `fact_table/store.py` — SQLite schema and transactional store.
- `fact_table/registry.py` — lineage/generation/credential-range tracking.
- `fact_table/ledger.py` — `FactTable`: atomic batched confirmation and queries.
- `fact_table/sources.py` — scripted replayable change log, counting streams,
  `DelayGate`, async stream.
- `fact_table/runner.py` — deterministic `drain_stream`, threaded and async
  fan-in runners.
- `fact_table/pymongo_adapter.py` — PyMongo sync/async change-stream adapters.
- `fact_table/scenario.py` — canonical narrative, recovery/performance demos,
  legacy contrast and CLI.
- `factledger_tests/` and `test/test_fact_ledger.py` — acceptance tests.

Root-level compatibility modules (`fact_ledger.py`, `factledger.py`,
`change_ledger.py`, `event_ledger.py`, `ledger.py`, `cdc_fact_table.py`)
re-export the same public API under common module names.
