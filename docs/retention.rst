.. _retention:

Result-Store Cleanup and Reports
================================

Huey's result store is a flat key/value namespace shared by task results,
revocation flags, locks and chord bookkeeping.  A result read through
``Result.get()`` (or ``Huey.result()``) is removed unless ``preserve=True`` is
used.  That default is convenient for one-shot reads but dangerous during
cleanup: an audit that reads a value to decide what to delete can consume the
value a scheduled task still needs, and a missing value can then look like a
transient read failure.

``huey.contrib.retention`` keeps the three operations separate.  All of them
are available from the CLI (``huey-retention``, installed next to
``huey_consumer``) and from Python.

Audit (read-only)
-----------------
``audit(huey)`` reads ``result_items()``, ``peek_data()``, ``enqueued_items()``
and ``scheduled_items()``.  None of these remove data, and the audit never
calls ``get``, ``pop_data`` or ``Result.get``.  Every key is classified:

``release``
    No pending or scheduled task references the key, it is a task result, and
    its input is available for recomputation.
``retain``
    Referenced by a pending or scheduled task, pinned by the caller, or an
    opaque key (``r:<id>`` revoke flag, ``*.rt``, locks, rate-limit windows,
    ``chord:*``).
``already-gone``
    The result was already consumed, but a readable report copy or a recorded
    input exists.
``missing-input``
    No readable value, no report copy and no recorded input.  The entry
    carries the actual observed state (for example ``EmptyData`` or an
    ``UnpicklingError``) so it is not reported as a flaky read.

``inspect(huey, keys)`` performs the same non-consuming read for one key and
returns the observed state, a digest and a short value representation.

Records and report copies
-------------------------
Huey does not keep the input of a completed task, so a historical report can
only be recomputed if its input was recorded when the report was produced:

.. code-block:: python

    from huey.contrib import retention

    retention.record_input(huey, result.id, task_class,
                           args=(report_date,), kwargs={},
                           report_key='report:2026-12-11')
    retention.record_report(huey, '2026-12-11', task_class,
                            args=(report_date,), kwargs={},
                            result=value)

A report may contain intermediate results that were consumed by a default
``get()``.  ``record_report(..., items={...})`` keeps those values readable
with the report, so the report remains available even after the backend result
is gone.  Records are ordinary non-result key/value entries and are retained
by every audit.

If the input lives outside Huey storage, pass a catalog object with
``input_for(key)``, ``is_report(key)`` and optionally ``keys()`` and
``report_key_for(key)``.  With ``reports_all=True`` every result that is not
referenced by a task must have an input before it can be released.  When the
flag is false (the default), only keys named by ``report_keys`` or
``catalog.is_report()`` require stored input; unnamed results are treated as
disposable.

Apply and receipts
------------------
``apply(huey, audit)`` writes a quarantine copy of each candidate, re-reads the
schedule, and deletes only values whose bytes still match the audit digest.  A
receipt is stored in Huey storage under ``retention:receipt:<id>`` and contains:

* the released keys and their quarantine keys,
* every retained key with its reason and dependent task id,
* the pending and scheduled task inputs observed at commit time,
* the value digest observed for each key.

The receipt is retrievable with ``load_receipt(huey, id)`` and
``list_receipts(huey)``.

Rollback
--------
``rollback(huey, receipt_id)`` restores the quarantined bytes, re-audits, and
records the result in the receipt.  Its ``rollback.cannot_release`` list names
the restored keys that still cannot be released, with the reason (for example
a scheduled task that now references one).  Restored keys are releasable again,
so pass ``keep=receipt['rollback']['restored']`` to the next audit if the
receipt's evidence must keep protecting them until an operator clears them.

Cancellations
-------------
A task that is revoked and later restored is still in the schedule, so its
arguments (and any result id among them) remain visible to the audit and to
``apply``.  ``apply`` re-reads the schedule once more immediately before
deleting, covering the window in which a reservation is cancelled and restored
while cleanup is being prepared.  Results are never the only copy of the input:
the scheduled task's serialized data is untouched.

Missing input
-------------
A report whose copy and input are both gone is reported as ``missing-input``
and is never released.  ``reopen`` raises ``ReportUnavailable`` with
``observed`` describing the actual read (state, error type and message).
``inspect`` reports ``missing`` or ``unreadable`` with the same detail.

Verify after cleanup
--------------------
``verify(huey, receipt_id)`` gathers the evidence needed to decide what may be
released after a rollback:

* ``reopened`` -- reports actually recomputed from stored input, with the input
  used and whether they match the readable copy.
* ``scheduled_results`` -- for each scheduled task in the receipt, whether the
  results among its arguments are still readable.  Reads are non-destructive.
* ``retention`` -- the receipt's decision, outcome and reason for every key,
  including the dependent task id.
* ``rollback`` -- the restored, unrestorable and cannot-release evidence from
  the last rollback, if any.

The CLI equivalent is ``huey-retention app.huey verify --receipt ID``.

Command line
------------
.. code-block:: console

    $ huey-retention app.huey audit
    $ huey-retention app.huey audit --save audit.json
    $ huey-retention app.huey apply --receipt-id 2026-12-11
    $ huey-retention app.huey receipt 2026-12-11
    $ huey-retention app.huey rollback --receipt 2026-12-11
    $ huey-retention app.huey verify --receipt 2026-12-11
    $ huey-retention app.huey reopen <task-id>
    $ huey-retention app.huey inspect <task-id> report:2026-12-11

``-k/--keep`` retains a key or a file of keys; ``-r/--report-key`` names a
known report result, ``-i/--input-key`` reads a recorded input,
``--catalog`` names an external catalog and ``--reports-all`` requires input
before releasing any result.  ``--json`` is accepted before or after the
sub-command.

Python API
----------
.. py:module:: huey.contrib.retention

.. py:function:: audit(huey, pins=(), known_keys=(), report_keys=(), inputs=None, references=None, catalog=None, keep=(), reports_all=False, now=None)

    Return an :py:class:`Audit`.  Read-only.  ``catalog`` may supply
    ``input_for``, ``is_report``, ``keys`` and ``report_key_for``.

.. py:function:: inspect(huey, keys=None)

    Return a list of observed states for ``keys`` without consuming them.

.. py:function:: apply(huey, audit, receipt_id=None, guard=None, now=None)

    Delete the audit's ``release`` entries and store a receipt.  ``guard`` is
    an optional callable; while it returns true, deletion is deferred.

.. py:function:: rollback(huey, receipt_id, now=None)

    Restore a receipt's released values and re-audit.

.. py:function:: reopen(huey, key, receipt=None, promote=True, catalog=None)

    Recompute a result from its recorded input.  Raises
    :py:class:`ReportUnavailable` when no input exists.

.. py:function:: reopen_report(huey, report_key)

    Recompute a report from the input stored in its report record.

.. py:function:: verify(huey, receipt_id, reopen_key=None, catalog=None)

    Reopen reports and report the scheduled task's result state plus the
    receipt's retention basis.  Read-only unless a report is promoted.

.. py:function:: reservation_keys(audit)

    Return the keys protected by reservations seen at audit time, including
    tasks that were temporarily revoked before ``apply``.

.. py:function:: record_input(huey, key, task, args=None, kwargs=None, report_key=None)

    Record the input needed to recompute ``key``.

.. py:function:: record_report(huey, report_key, task, args=None, kwargs=None, result=None, items=None)

    Store a readable report copy plus its input and any consumed intermediate
    results.

.. py:exception:: ReportUnavailable

    No input or readable copy exists.  ``observed`` describes the actual read.

.. py:exception:: ReportConflict

    The stored input does not match the input recorded in the receipt.
