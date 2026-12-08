# Scope-Aware Inventory Recovery over HTTP CloudEvents

`cloudevents.inventory` reconstructs per-scope inventory from HTTP CloudEvent
proofs. It is built on top of the repository's own CloudEvents SDK and stores
every proof durably before it can affect the materialised ledger.

## Event model

All inbound messages are CloudEvents v1.0 (`com.example.inventory.*`) carrying
a `(warehouse, category)` scope and a monotonic per-scope `sequence`.

| Type | Payload | Role |
| --- | --- | --- |
| `...manifest.v1` | `page_count` | Declares a baseline volume and its pages |
| `...page.v1` | `manifest_id`, `page`, `items[]` | One page of a manifest |
| `...delta.v1` | `ops[]` (`upsert`/`delete`) | Increment after the baseline |

Both HTTP content modes are parsed with the real SDK
(`cloudevents.core.bindings.http.from_binary_event`,
`from_structured_event`, plus an `from_http_event` cross-check). Envelope
validation therefore runs through the SDK before any payload field is trusted;
payload-level rules are enforced in `inventory/events.py`.

## Recovery rules

`InventoryService.recover()` processes each approved scope independently from
the durable, append-only event log:

1. **Authorization** — a proof counts only if its source is granted for the
   exact scope. Unauthorized proofs are receipted but never applied; a scope
   with no authorized manifest is reported as `skipped_unauthorized`.
2. **Completeness** — a manifest is materialised only when every page
   `1..page_count` has arrived from an authorized source. A missing page keeps
   the previous ledger rows intact (`skipped_incomplete`); it is never treated
   as an empty inventory.
3. **Newest baseline wins** — the authorized manifest with the highest
   sequence is the baseline. A late, older manifest cannot overwrite newer
   increments and leaves the scope `up_to_date`.
4. **Exactly-once deltas** — authorized deltas newer than the baseline are
   replayed in sequence order, recorded in `applied_deltas`, and never applied
   twice, including across process restarts and duplicate redeliveries.
5. **Deletions** — `delete` ops remove rows only inside a fully proven scope,
   so the expected absence is materialised while unproven rows are untouched.

Each scope is rewritten in its own SQLite transaction. Repairing one scope
therefore costs only that scope's rows. At 102,000 items across 80 scopes, a
small-scope (50-row) repair measures ~2% of full-rebuild reads and ~0.1% of
writes — well under the one-tenth budget.

## Durability and crash semantics

Ingestion writes the event log entry and its receipt in one committed
transaction (`synchronous=FULL`, WAL). Crash hooks fire at named points:

- `before_receipt:<id>` — inside the transaction, before commit: the whole
  receipt rolls back, so restart and redelivery see no partial state;
- `after_receipt:<id>` — immediately after commit: the receipt survives and
  redelivery returns a deduplicated receipt.

`python -m cloudevents.inventory.worker` runs a JSON scenario in an OS
process and uses `os._exit` at armed checkpoints. `tests/test_inventory/
test_crash_recovery.py` crashes a real worker process and reopens the on-disk
database from a second process for the manifest, page and delta events.

## Published results

`publish_snapshot(label)` stores an immutable snapshot keyed by a canonical
receipt hash. Live recovery continues on the working ledger, while
`reopen_snapshot(receipt_hash)` returns the previously published rows, so a
pre-recovery release always reopens from its original receipt.

## Test layout

- `tests/test_inventory/test_http_events.py` — SDK validation of both modes
  and rejection of malformed events.
- `tests/test_inventory/test_scenarios.py` — missing pages, unauthorized
  sources, late baselines, exactly-once deltas, independent warehouses.
- `tests/test_inventory/test_crash_recovery.py` — real process crashes on both
  sides of the durable receipt for every event kind.
- `tests/test_inventory/test_performance.py` — 100k+ items, scoped repair
  under one tenth of full-rebuild I/O.
- `tests/test_inventory/test_snapshots.py` — published results reopen from
  their original receipts, including from a fresh process.
- `tests/test_inventory/test_narrative.py` — the full incident timeline in one
  end-to-end scenario.
