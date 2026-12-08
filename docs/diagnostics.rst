Load diagnostics
================

`Schema.load <marshmallow.Schema.load>` can optionally collect a bounded trace
of what happened during a run.  Diagnostics are opt-in: they are only produced
when you pass a :class:`Diagnostics <marshmallow.diagnostics.Diagnostics>`
object, and they are never retained on the schema afterwards.


Basic usage
-----------

.. code-block:: python

    from marshmallow import Diagnostics, Schema, ValidationError, fields

    diagnostics = Diagnostics(page_order="page-42", rule_generation="area-rules/7")

    try:
        schema.load(page, many=True, diagnostics=diagnostics)
    except ValidationError:
        report = diagnostics.report
        for record in report.records:
            print(record.stage, record.original_slot, record.message)
        print(report.missing_evidence())

Each :class:`ErrorRecord <marshmallow.diagnostics.ErrorRecord>` carries:

``stage``
    The pipeline stage that produced the error: ``pre_load_collection``,
    ``pre_load_item``, ``deserialize``, ``field_validate``,
    ``validates_schema_collection``, ``validates_schema_item``,
    ``post_load_item`` or ``post_load_collection``.

``original_slot`` / ``current_slot``
    The input row's original position and the position when the error was
    produced.  These differ when ``pre_load`` reordered rows.  If the original
    position cannot be proven, ``original_slot`` is `None` and
    ``"original_slot"`` appears in ``missing_evidence``.

``page_order`` / ``rule_generation`` / ``run_id`` / ``exit_status``
    Context tokens copied onto every record.  :meth:`ErrorRecord.key` and
    :meth:`RunReport.groups` group by this full context, so the same message
    from different runs, page orders, rule generations, or process exits is
    never merged into one incident.

.. code-block:: python

    report.records_for(message="Invalid area code.")
    report.affected_rows()          # original slots with at least one error
    report.dependencies()           # fields, rules, and stages involved
    report.order_history            # (stage, order_id) identity changes
    report.missing_evidence()       # evidence the budget/identity could not keep


Write receipts
--------------

Every accepted, replaced, or dropped field has an independent receipt:

.. code-block:: python

    diagnostics = Diagnostics(capture_all_writes=True)
    # ...
    report.writes_for(slot=3, field_name="area")
    # [WriteReceipt(action='accept', ...), WriteReceipt(action='drop', ...)]

Receipts have their own identifiers.  A value that merely appears in
``ValidationError.valid_data`` is therefore distinguishable from a value that
was actually written.  Full digests are only stored for small runs or error
rows; on large pages, only compact per-row masks are kept, and the report
lists the missing detail.


Memory budget
-------------

Diagnostics are bounded.  ``Diagnostics(max_memory_bytes=...)`` defaults to
64 MiB.  When the budget runs out, detail such as write receipts is dropped
first; error records are retained up to the hard limit.  ``report.truncated``
and ``report.missing_evidence()`` say what was dropped.


Replay
------

:meth:`RunReport.replay` re-runs a page using a bounded rule cache.  Successful
per-item rule outcomes are reused, so an unchanged 100k-row page does not call
external rules again for every row.  Rejected inputs are deliberately not
cached, so a replay either re-proves the rejection or shows the repair.

.. code-block:: python

    outcome = diagnostics.report.replay(schema, page)
    assert outcome.report.cache_hits > 0

.. warning::

    Replay needs the complete page when collection-level rules are present.
    Trimming the page would change their meaning; pass the full page and use
    ``rows=`` only to identify the rows you care about in the outcome.
