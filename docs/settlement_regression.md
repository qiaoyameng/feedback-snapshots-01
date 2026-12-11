# Settlement Report Regression

The `settlement_reports` package is a local, real-database acceptance
regression for the migration from the old scalar report exit to the new
multi-column settlement JSON exit. It runs against SQLite through
`databases` + `aiosqlite`; no external database or network is required.

## The two report exits

**Old scalar exit** — [`settlement_reports/old_exit.py`](../settlement_reports/old_exit.py)
wraps `Database.fetch_val`. The raw driver contract is preserved exactly:

- no query row, a SQL `NULL` value, or `SUM(amount)` over no input all
  return `None`;
- a genuine signed zero returns the integer `0`, never `None` and never a
  blank cell. The legacy renderer only maps `None` to `""`; `0` renders as
  `"0"` (the `value or ""` cleanup is deliberately not used).

**New structured exit** — [`settlement_reports/new_exit.py`](../settlement_reports/new_exit.py)
reads detail columns with `fetch_all` and the aggregate columns
(`COUNT(*)`, `COUNT(amount)`, `SUM(amount)`) with `fetch_one` as two
independent channels. The settlement JSON records, per group:

- `detail_query_returned_rows` and the preserved `details` list;
- `aggregate_row_returned` plus `aggregate.detail_count` /
  `non_null_amount_count` / `amount_total`;
- `amount_known` and `total_state` (`known`, `explicit_zero`, `unknown`);
- `status` one of `empty`, `settled_zero`, `amount_unknown`, `settled`.

Every structured run hands back a
[`StatusReceipt`](../settlement_reports/receipt.py): a JSON document with its
own `receipt_id` / `export_id`, snapshot markers, pages and group results.
Receipts are written atomically and can be reopened with
`StatusReceipt.load` or `ReceiptStore.load`; identity is always the receipt
id, never the numeric payload hash.

## Acceptance scenarios

The runner in [`settlement_reports/runner.py`](../settlement_reports/runner.py)
builds a fresh real SQLite world and verifies:

- **A — explicit zero:** one signed detail with `amount = 0`; the new JSON
  is `settled_zero` with `amount_total = 0`, `amount_known = true`; the old
  scalar exit returns raw `0` and the cell `"0"`; the reopened receipt still
  reads the zero detail.
- **B — unknown amount:** one detail with `amount IS NULL`; the detail is
  preserved with `amount_state = "unknown"`, the aggregate count is `1`,
  `SUM` is `NULL`, and the group is `amount_unknown` (the NULL row still
  counts as one received detail).
- **C — empty detail channel versus count-zero aggregate:** the detail
  request returns zero rows (`details == []`, `status == "empty"`) while the
  same group's aggregate request returns one row with `detail_count == 0`.
  The two channels stay separate; the aggregate row is never turned into a
  signed detail.
- **Shared alias `amount`:** group `DA` is consumed by the scalar exit and
  group `DM` by the multi-column exit concurrently (`asyncio.gather`). The
  scalar group's legal zero survives even though the other group also selects
  a column aliased `amount`.
- **Cross-version pages:** a three-row group is read in two pages inside one
  `BEGIN` snapshot transaction. Between pages another connection commits a
  new `amount = 7` row. The first official report keeps amounts
  `[1, 2, 3]` (total 6) and its persisted receipt is unchanged on reopen;
  the next report uses a fresh snapshot and shows `[1, 2, 3, 7]` (total 13).
  The old scalar exit then reads the current empty group count `0` / amount
  `None` and the signed count `4` / sum `13`.
- **100,000-row segmented batch:** ten windows totaling exactly 100,000
  rows (eight normal windows of 10,000, a 19,999-row window with one NULL
  amount, and a one-row legal-zero window). Keyset fragments of at most
  1,000 rows are folded into O(1) counters with
  [`KeySetFragmentReader`](../settlement_reports/pagination.py); telemetry
  asserts the fragment bound and the exact row accounting. The NULL is
  excluded from the total but counts as a received detail; the zero window is
  `settled_zero` / `explicit_zero` and is distinguishable from the NULL
  window.
- **Recovery boundary:** the batch is interrupted after 21 fragments (two
  completed windows and the first fragment of `BW02`), with a checkpoint
  receipt persisted after every fragment. During the outage another
  connection adds two rows to the pending `BW02` tail and one late row to the
  already confirmed `BW00`. Reopening the same receipt resumes from the
  cursor: confirmed windows are not re-read (zero fragment rows), `BW02`
  absorbs exactly its two new rows, and the `BW00` sign-off stays frozen at
  10,000. The pre-recovery sign-offs (including a legacy confirmation) and
  the source-connection `SELECT 1` probe history are re-readable through the
  scalar port.
- **Claims and parallel receipts:** re-claiming with the same receipt is an
  idempotent replay with one ledger row; a different receipt for the same
  claim key is rejected. Two parallel exports of the identical zero group
  produce equal numeric payloads but distinct receipt/export ids, and the
  file store plus in-process registry never cross-bind the receipts.
- **Failure detection mutations:** negative-control mutants reproduce the
  three named failures — duplicate re-claim, treating the empty aggregate as
  a signed detail, and cross-version page stitching — plus the
  zero-to-blank cleanup / alias loss. The shared validators must reject every
  mutant; the check fails if any mutant escapes.

## Running the entry point

From the repository root with the locked virtualenv:

```sh
.venv/bin/python scripts/run_settlement_regression.py
```

The command prints a `PASS/FAIL` checklist, keeps the database, receipts and
separate exit artifacts under a temporary workdir (the path is printed), and
exits non-zero if any check fails. Use a fixed workdir and machine-readable
result:

```sh
.venv/bin/python scripts/run_settlement_regression.py \
    --workdir .regression-workdir \
    --json .regression-workdir/result.json
```

Emit one exit's artifact independently:

```sh
.venv/bin/python scripts/run_settlement_regression.py --emit-only scalar
.venv/bin/python scripts/run_settlement_regression.py --emit-only structured
```

The same acceptance is available as pytest tests (synchronous tests drive
`asyncio.run`, so `pytest-asyncio` is not required):

```sh
.venv/bin/python -m pytest -q -o addopts= tests/test_settlement_reports.py
```

Artifacts written by a full run include:

- `artifacts/old_scalar_output.json` — every old scalar report plus batch
  sign-off scalar reads;
- `artifacts/structured_settlement_output.json` — the new settlement JSON
  receipt for A/B/C/`DM`/`GZERO` and the batch window summaries;
- `artifacts/regression_result.json` — per-check evidence and pass state;
- `receipts/rcpt_*.json` — individual structured receipts;
- `receipts/batch-BATCH-100K-001.json` — the reopenable batch checkpoint;
- `acceptance.db` — the real SQLite database used by all queries.
