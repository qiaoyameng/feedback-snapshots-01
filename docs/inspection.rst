Inspection Conclusions from Colour-Coded Workbooks
===================================================

.. currentmodule:: xlrd.inspection

Old inspection workbooks often record a result with a cell's fill colour rather
than with text.  The same palette index can mean different colours in different
factories' workbooks, and a colour may be reused for notes in a later workbook
revision.  :mod:`xlrd.inspection` resolves each cell's colour through the
workbook's own palette before looking it up in a factory's rule table.

Reading one workbook
--------------------

.. code-block:: python

    import xlrd
    from xlrd.inspection import InspectionLedger

    ledger = InspectionLedger()
    ledger.add_rule_set(
        factory='A',
        version='2024-01',
        effective_from='2024-01-01',
        rules={
            'approved': {'rgb': (0, 128, 0), 'status': 'pass'},
            'rejected': {'rgb': (255, 0, 0), 'status': 'fail'},
            'remark':   {'rgb': (255, 204, 0), 'role': 'note'},
        },
    )
    ledger.ingest_workbook(
        'orders.xls',
        factory='A',
        work_order='WO-18',
        observed_at='2024-03-01',
        status_columns=[0],
    )

Each conclusion contains the workbook digest, sheet, cell address, XF index,
palette index and resolved RGB value, together with the rule set revision and
the rule that supplied the official meaning.  A cell whose written status and
formal fill colour disagree is kept as ``pending`` with both readings
available, and the cell appears in :meth:`InspectionLedger.conflicts`.  Blank
cells with only a decorative or note fill are recorded as ``unknown``.

Rule selection by observation date
----------------------------------

Rule sets are chosen by factory and by the date at which the work order was
observed.  A newer revision can be registered first and old orders can be
back-filled afterwards; they are still interpreted with the rules that were in
force on their observation date.  Work orders are scoped by factory, so two
factories may use the same work-order identifier without affecting each
other's results.  Results and conflict lists do not depend on the order in
which workbooks were ingested.

Receipts
--------

:meth:`InspectionLedger.issue_receipt` freezes a work order's conclusions.
The returned :class:`Receipt` is JSON-serialisable and can be reopened later
with :meth:`InspectionLedger.open_receipt`, even after new imports have
changed the ledger's latest conclusions.
