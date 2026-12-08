# `order_api` — external order partial-update subsystem

A reference implementation for the GSB1109-PERSONAL-62900 scenario, built
**on top of real Marshmallow 4.4 loading** (the repository's `src/marshmallow`
is used unchanged).  It solves the mixed-client dotted-key problem and the
request-scope/concurrency hazards described in the task:

* old clients send flat keys whose dots are literal field names, e.g.
  `"items.0.sku"` is one declared `data_key`;
* new clients send the same-looking string as a path through
  `items` (list) → slot `0` → cell `sku`;
* each request may approve **only exact cells** (e.g. `items.0.sku`) that are
  allowed to be missing; approvals never widen to whole slots/lists and are
  scoped to one order + one request grant;
* absent / explicit-empty / present-bad values are distinguished;
* validation failures leave the persisted order untouched and the order can
  be reopened and resubmitted;
* error receipts carry the original external key plus the correct array
  slot (never only internal attribute names);
* retries are idempotent and concurrent retries join the in-flight attempt;
  concurrent requests for different orders cannot contaminate each other.

## Layout

- `keypaths.py` — immutable schema tree (`KeyTree`), dotted-key resolution
  with exact-literal precedence, path expansion, exact approval scope,
  path-aware loading that delegates every cell to real
  `marshmallow.fields.Field.deserialize` / `Schema.load`, and error
  flattening/remapping to original external keys and slots.
- `schemas.py` — `OrderSchema` (v2 nested protocol), `LegacyOrderPatchSchema`
  (v1 flat dotted `data_key` fields), shared `LineItemSchema` declaration used
  by both `items` and `gift_items`, and seed orders.
- `store.py` — thread-safe atomic JSON order store (per-order locks,
  temp-file + `os.replace` commits) and `IdempotencyTable`.
- `service.py` — `GrantAuthority`, `OrderUpdateService` (grant verification,
  precise load, tri-state merge, transactional commit, retry/replay,
  scenario delay/fault hooks), legacy-path rebase to canonical nested paths.
- `server.py` — transport-agnostic `Application.dispatch` plus a stdlib
  `ThreadingHTTPServer` (real local HTTP, shared instance across threads).
- `scenario.py` — the scripted end-to-end acts and a transport abstraction
  (`HttpTransport` over urllib; `DispatchTransport` in-process).

## HTTP surface (one shared instance)

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/healthz` | health check |
| `POST` | `/orders` | create an order from a full valid payload (real `Schema.load`) |
| `GET` | `/orders` | all persisted records |
| `GET` | `/orders/<order_id>` | one order record |
| `POST` | `/orders/<order_id>/reopen` · `/close` | lifecycle |
| `POST` | `/api/v2/orders/<id>/approvals` | issue an exact-cell grant `{"slots": ["items.0.sku"]}` |
| `POST` | `/api/v2/orders/<id>/patches` | new-client dotted/nested patch; header `X-Approval-Grant: gr_...`, `Idempotency-Key: ...` |
| `POST` | `/api/v1/orders/<id>/approvals` · `/patches` | legacy client with literal dotted field names |
| `POST` | `/internal/orders/<id>/patch` | old internal-name entry: plain `OrderSchema.load(partial=True)` |

Scenario hooks (verification only): `X-Scenario-Delay: <seconds>` and
`X-Scenario-Fault: late_commit`.

## Semantics

- **Approval scope**: grant slots are resolved against the schema tree; a
  slot that is not an exact declared cell is rejected (422) at grant time.
  The engine excuses a missing required cell only when its canonical path is
  in the grant set.  Schema/field objects are never mutated, so a grant for
  `items.0.sku` cannot relax the shared `LineItemSchema` list (`gift_items`)
  or another order.
- **Three states**: a key never sent with an exact approval is recorded
  `absent_approved` and the stored value is kept; a present `null`/`""`/`[]`
  that passes Marshmallow is recorded `explicit_empty` and applied; a present
  invalid value (or `null` where `allow_none` is false) produces a mapped
  error and aborts the whole request before any commit.
- **Errors**: each `OrderError` has `code`, `key` (the exact wire spelling),
  `path` (numeric segments as array indices), `slot`, `field`, and the real
  Marshmallow messages.
- **Retry/concurrency**: `Idempotency-Key` plus a body hash dedupes retries;
  a concurrent identical retry waits for the owner and replays its receipt
  (`idempotent_replay: true`) without a second commit.  Same key with a
  different body returns 409.  Per-order locks serialize read-merge-commit;
  the persisted file is replaced atomically.

## Reproducing the verification

```sh
# Focused + baseline tests
.venv/bin/python -m pytest -q tests/test_order_api.py tests/test_order_http.py \
  tests/test_deserialization.py tests/test_decorators.py \
  tests/test_error_store.py tests/test_schema.py

# Real local HTTP scenario (normal / late failure / concurrent retry),
# compares actual persisted orders and writes
# artifacts/order_verification_report.json
.venv/bin/python scripts/verify_order_scenario.py

# 200k interleaved messages: paired p95 ratio <= 1.10 and
# new-process peak RSS delta <= 64 MiB -> artifacts/bench_200k_gate.json
.venv/bin/python scripts/bench_order_pipeline.py --gate --n 200000

# Everything above in one command
scripts/verify.sh
```

In sandboxes that deny loopback sockets, `verify_order_scenario.py`
automatically uses `DispatchTransport`, which drives the same
`Application.dispatch` routing and handler logic; `tests/test_order_http.py`
also exercises the real `BaseHTTPRequestHandler` framing over a fake socket
and skips only the live-TCP roundtrip when `bind(127.0.0.1)` is denied.

## Measured results on the development machine (macOS, Python 3.12)

- Scenario runner: **64/64 checks pass** over the dispatch transport (the
  real-TCP path is exercised by `tests/test_order_http.py` and runs in any
  environment that allows loopback); the full repository suite is
  **1222 passed, 1 skipped** (the skip is the live-TCP test inside the
  socket-denying development sandbox).
- 200k interleaved messages gate (`scripts/bench_order_pipeline.py --gate`):
  the median of seven paired same-repeat normal-request p95 ratios is
  **≈ 1.075** (limit 1.10; uncontended repeats cluster at 1.03–1.09), and
  the fresh-process peak-RSS delta is **−0.42 MiB** (limit 64 MiB).  The new
  pipeline processes all 200k mixed-shape messages with zero loading errors.
  See `artifacts/bench_200k_gate.json`,
  `artifacts/order_verification_report.json` and
  `artifacts/last_persisted_orders.json` for the latest run.
