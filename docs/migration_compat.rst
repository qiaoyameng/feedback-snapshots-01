.. _migration-compat:

Dual-generation metering migration
====================================

The ``marshmallow.migration`` package is a reference compatibility layer for
running two generations of a metering/inventory API in parallel:

* the **old (v1)** interface sends a flat gram count:
  ``{"request_id": ..., "warehouse_id": ..., "device_id": ..., "item_id": ...,
  "grams": 1250}``;
* the **new (v2)** interface sends an amount-style quantity sub-object:
  ``{"quantity": {"amount": "1.25", "unit": "kg"}}``.

The two payloads can look different while describing the same physical mass.
The layer normalizes every quantity to exact ``Decimal`` grams, reconciles the
two sources into one canonical entity, and provides old-style reports, new-style
ledgers, conflict records, explicit-clear tombstones and rollback exports.

The implementation is intentionally built on marshmallow schemas
(``OldRequestSchema`` / ``NewRequestSchema``) for request validation and on the
response schemas (``OldReportRowSchema`` / ``NewLedgerRowSchema`` /
``ConflictOutSchema``) for verified output shapes.

Semantic contract
-----------------

Identity is ``(warehouse_id, device_id, item_id, metric)``.  The device scope is
part of the identity: the same-named quantity (for example ``weight`` of
``rice``) on two scales is two records and never cross-contaminates.

For every inbound quantity field there are three distinct cases:

.. list-table::
   :header-rows: 1
   :widths: 30 35 35

   * - Wire shape
     - Meaning
     - Ledger effect
   * - Present value (including ``0``)
     - A measurement of the physical quantity
     - Normalize to grams; create / reconcile / update the canonical value
   * - Explicit revocation (``"revoke": true``, ``"action": "revoke"`` or an
         explicit JSON ``null`` for ``grams``/``quantity``)
     - The current turn deliberately empties the record
     - Canonical quantity becomes empty and a durable cleared tombstone is
       stored
   * - Field or nested ``quantity`` key absent
     - No measurement opinion (a dropped rollback field, a metadata retry)
     - State is preserved; history is never used to fill the gap

Two equivalent claims (``1250 g`` and ``1.25 kg``, for example) collapse to
**one** entity row.  Both source claims are retained as provenance
(``state.claims``), but the old report and the new ledger each contain exactly
one row for the entity.  Two non-equivalent claims produce a
``ConflictRecord`` whose ``entries`` name both sources, both normalized gram
values and the original wire fragments; the canonical value is not moved until
``ReconciliationLedger.resolve_conflict`` is called explicitly.

Only an explicit revocation in the current request makes the real quantity
empty.  In particular, a rollback envelope that accidentally omits the quantity
field is a no-op and cannot resurrect a record that the warehouse had cleared.

Display units are rendering only.  ``CompatibilityGateway.new_ledger(unit=...)``
renders the canonical grams in ``g``/``kg``/``mg``/``t``/``lb``/``oz`` (plus
localized aliases such as ``公斤``/``克``).  Changing the display unit never
changes the canonical grams, so the old report keeps reading the true stock --
this is the root-cause fix for the incident where a display-unit change made
the old side read back a fraction of the inventory.

Persistence and reopen
----------------------

``ReconciliationLedger`` is event-sourced and optionally appends every applied
command to a JSONL journal (pass a path to the constructor or to
``CompatibilityGateway``).  Opening a ledger at the same path replays the
journal, rebuilds entity state, conflicts, history and the ``request_id``
idempotency cache.  A close/reopen after writing only the old side (or only the
new side) therefore makes both views reconcile to the same entity.

Request retries are idempotent by ``request_id``: an interleaved resubmission of
the same request returns ``outcome="duplicate"`` and is applied once.

Cohort fast path and performance budget
---------------------------------------

``MigrationCohort`` scopes the entities that take the full dual-write
reconciliation path.  A v1 request for an entity outside the cohort is
validated by the unchanged ``LegacyOldEndpoint`` and stored with one cohort
membership check -- it never enters reconciliation, journaling or Decimal
conversion.  The measured p95 overhead of this fast path relative to the
standalone legacy endpoint is about 2--6% (budget: at most 20%; see
``performance/migration_compat_bench.py``).

Backfill and memory budget
--------------------------

``BackfillRunner`` streams a legacy source in batches (``ListOldSource`` for
tests, ``SqliteOldSource`` for realistic scale with keyset pagination).  Failed
batches are retried by cursor: the retry queue stores only
``(BatchCursor, attempt)`` tokens and the batch rows are re-read from the
source, so a retry storm never buffers full row sets.  At 120,000 rows with
every third batch failing once, the traced Python peak of the scan/retry
working set is about 0.2 MiB (budget: 64 MiB extra peak).

Verification
------------

The complete acceptance narrative (both request versions, responses,
interleaved retries, conflicts, clears, reopen, rollback replay, backfill and
both non-functional budgets) is executable:

.. code-block:: shell

    .venv/bin/python examples/migration_acceptance.py

It prints one ``[PASS]``/``[FAIL]`` line per criterion and exits non-zero on
failure.  The focused regression suite is:

.. code-block:: shell

    .venv/bin/python -m pytest -q tests/test_migration_compat.py

The standalone NFR benchmark is:

.. code-block:: shell

    .venv/bin/python performance/migration_compat_bench.py

A minimal programmatic example:

.. code-block:: python

    from marshmallow.migration import CompatibilityGateway, MigrationCohort

    gateway = CompatibilityGateway(journal_path="migration-journal.jsonl",
                                 cohort=MigrationCohort.all())

    gateway.handle_v1({"request_id": "r1", "warehouse_id": "wh",
                       "device_id": "scale-A", "item_id": "rice", "grams": 1250})
    gateway.handle_v2({"request_id": "r2", "warehouse_id": "wh",
                       "device_id": "scale-A", "item_id": "rice",
                       "quantity": {"amount": "1.25", "unit": "kg"}})

    assert gateway.old_report("wh")[0]["grams"] == 1250
    assert gateway.new_ledger("wh")[0]["quantity"] == {"amount": "1.25", "unit": "kg"}
    assert gateway.reconcile("wh").consistent

    # Rollback to the old generation exports an explicit clear for emptied rows.
    for payload in gateway.rollback_v1_requests("wh"):
        ...
