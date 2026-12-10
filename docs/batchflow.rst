Batch collection and delivery (``xlrd.batchflow``)
==================================================

``xlrd.batchflow`` is an auditable companion to the classic ``xlrd`` Excel
import path.  It handles collection jobs that receive old ``.xls`` work
orders one split work page at a time:

* a stable manifest in the intake directory declares each batch id, the
  original work-page numbers it requires and an optional resend flag;
* a batch is assembled and delivered only when **every** required page has
  really arrived (never a half batch on the first page);
* complete pages are spilled to disk and only a bounded LRU cache (default
  three complete pages) stays resident;
* complete batches are delivered as soon as their coverage is complete, so
  one batch can ship while other batches are still waiting;
* the downstream receiving station is a real directory that publishes
  persistent receipts keyed by stable batch id;
* restart/recovery queries those receipts, adopts in-doubt deliveries,
  resends only what the station never accepted, and keeps exactly one row
  per batch in the delivery list;
* ordinary single-page ``.xls`` work orders that no manifest batch requires
  keep going through ``xlrd.open_workbook`` / the ``runxlrd.py`` flow.

Command line
------------

The command is available as ``python -m xlrd.batchflow`` (and as the
``scripts/batchflow.py`` script / the ``batchflow`` console script when the
package is installed).

Prepare an intake directory containing a manifest and the arriving page
files.  Manifest filenames ``manifest.json``, ``batch_manifest.json``,
``batches.json``, ``batches.csv`` and friends are auto-discovered.  A JSON
manifest looks like::

    {
      "batches": [
        {"batch_id": "BATCH-ALPHA", "pages": [1, 8, 15], "resend": false},
        {"batch_id": "BATCH-BRAVO", "pages": ["02", "工作页09"], "resend": true}
      ]
    }

Page original numbers are resolved from, in order: an explicit API hint or
sidecar JSON, the file name (``work_page_07.xls``, ``工作页07.xls``,
``Page 7.xls``), the worksheet name (except Excel's default ``Sheet 1``),
and a marker cell such as ``PAGE_NO`` / ``工作页原号`` next to its value.

Run one collection pass (recover any prior checkpoint, scan the inbox,
assemble and deliver)::

    python -m xlrd.batchflow collect \
        --inbox ./inbox --workdir ./batch-state --receiver ./downstream \
        --max-resident 3 --json

After a pause, crash or restart, reconcile the checkpoint with the
station's persistent receipts::

    python -m xlrd.batchflow recover \
        --workdir ./batch-state --receiver ./downstream --json

Inspect coverage and status::

    python -m xlrd.batchflow status --workdir ./batch-state
    python -m xlrd.batchflow coverage --workdir ./batch-state --batch BATCH-ALPHA
    python -m xlrd.batchflow receipt --receiver ./downstream --batch BATCH-ALPHA

Cross-check logs, spilled pages, bundles, the delivery list and receipts::

    python -m xlrd.batchflow audit --workdir ./batch-state --receiver ./downstream

Route a normal single-page old Excel work order through the original dump
path::

    python -m xlrd.batchflow legacy ./tests/samples/ragged.xls

On-disk records
---------------

Under ``--workdir``:

* ``state/checkpoint.json`` — durable per-batch state machine and page
  registry;
* ``delivery_manifest.json`` — the deduped delivery list (one row per batch);
* ``logs/events.jsonl`` — append-only audit event stream;
* ``logs/resources.jsonl`` and ``resource_report.json`` — resident-page
  resource records and the observed high-water mark;
* ``pages/data/<page-key>.json`` — spilled complete pages;
* ``pages/origin/`` — byte-for-byte preserved original ``.xls`` pages;
* ``pages/receipts/`` and ``pages/intake_receipts.jsonl`` — collection
  receipts;
* ``artifacts/batches/<batch-id>/bundle.json`` plus ``origin/`` — the real
  delivered batch product;
* ``outbox/dispatches/<dispatch-id>.json`` — outgoing dispatch records;
* ``legacy/`` — original single-page intake records and row dumps;
* ``reports/status.json``, ``reports/coverage.json``,
  ``reports/delivery_list.md`` and ``reports/audit_report.json`` — review
  views.

The receiving station (``--receiver``) contains
``receipts/<batch-id>.json`` (the persistent queryable receipt),
``receipt_history.jsonl`` (every acceptance/duplicate/re-accept event) and
versioned ``packages/<batch-id>/<digest>/`` copies of delivered bundles.

Python API
----------

.. code-block:: python

    from xlrd.batchflow import BatchFlow

    flow = BatchFlow(
        workdir="./batch-state",
        inbox="./inbox",
        receiver_dir="./downstream",
        resident_limit=3,
    )
    flow.ingest_file("./inbox/work_page_01.xls")
    flow.ingest_file("./inbox/work_page_02.xls")
    report = flow.recover()          # restart reconciliation
    audit = flow.audit()              # cross-check everything
    print(flow.coverage("BATCH-ALPHA"))

The same capability is re-exported from compatibility modules
``xlrd.batch``, ``xlrd.batch_delivery`` and ``xlrd.batch_collector``, and
from top-level ``batch_delivery`` / ``batch_collector`` modules and the
``batchflow`` package.
