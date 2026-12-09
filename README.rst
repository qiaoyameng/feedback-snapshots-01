xlrd
====

|Build Status|_ |Coverage Status|_ |Documentation|_ |PyPI version|_

.. |Build Status| image:: https://circleci.com/gh/python-excel/xlrd/tree/master.svg?style=shield
.. _Build Status: https://circleci.com/gh/python-excel/xlrd/tree/master

.. |Coverage Status| image:: https://codecov.io/gh/python-excel/xlrd/branch/master/graph/badge.svg?token=lNSqwBBbvk
.. _Coverage Status: https://codecov.io/gh/python-excel/xlrd

.. |Documentation| image:: https://readthedocs.org/projects/xlrd/badge/?version=latest
.. _Documentation: http://xlrd.readthedocs.io/en/latest/?badge=latest

.. |PyPI version| image:: https://badge.fury.io/py/xlrd.svg
.. _PyPI version: https://badge.fury.io/py/xlrd


xlrd is a library for reading data and formatting information from Excel
files in the historical ``.xls`` format.

.. warning::

  This library will no longer read anything other than ``.xls`` files. For
  alternatives that read newer file formats, please see http://www.python-excel.org/.

Cell comments are available through ``Sheet.cell_note_map``. Hyperlinks are
available through ``Sheet.hyperlink_list`` and ``Sheet.hyperlink_map``.

The following are also not supported but will safely and reliably be ignored:

*   Charts, Macros, Pictures, any other embedded object, **including** embedded worksheets.
*   VBA modules
*   Formulas, but results of formula calculations are extracted.
*   Autofilters, advanced filters, pivot tables, conditional formatting, data validation

Password-protected files are not supported and cannot be read by this library.

Quick start:

.. code-block:: bash

    pip install xlrd
    
.. code-block:: python

    import xlrd
    book = xlrd.open_workbook("myfile.xls")
    print("The number of worksheets is {0}".format(book.nsheets))
    print("Worksheet name(s): {0}".format(book.sheet_names()))
    sh = book.sheet_by_index(0)
    print("{0} {1} {2}".format(sh.name, sh.nrows, sh.ncols))
    print("Cell D30 is {0}".format(sh.cell_value(rowx=29, colx=3)))
    for rx in range(sh.nrows):
        print(sh.row(rx))

From the command line, this will show the first, second and last rows of each sheet in each file:

.. code-block:: bash

    python PYDIR/scripts/runxlrd.py 3rows *blah*.xls

Errata reconciliation
---------------------

The repository also ships ``errata_recon``, an operator-facing tool for
reconciling published ledger sheets against TXT errata and signed movement
permits.  It reads the same ``.xls`` files as :mod:`xlrd` and never rewrites
published coordinates in place.

Key rules it enforces:

* an errata cell is a *published* coordinate; after a row insertion the
  original transaction may live in the next row and is only adopted when a
  signed movement permit covers that move;
* same-number/same-old-value rows on another page with the same name are
  reported as candidates, never assumed to be the match;
* a paired debit/credit ticket is atomic; one failing old-value check leaves
  both sides unchanged;
* an approval already processed by an earlier run is accepted once and does
  not produce a second posting; the remaining side of the pair may still post;
* a successfully issued ticket can be reopened and re-sent without adding a
  second acceptance record;
* an adjustment of the same amount against another original document keeps
  its own acceptance.

Quick start with the committed demo fixtures:

.. code-block:: bash

    python examples/errata/demo.py
    # or, without touching fixtures:
    python -m errata_recon.cli report \
        --page-map MAIN=tests/samples/errata/ledger_main.xls \
        --page-map ALT=tests/samples/errata/ledger_alt.xls \
        --errata tests/samples/errata/errata.txt \
        --permits tests/samples/errata/permits.json \
        --approvals tests/samples/errata/approvals.json \
        --origins tests/samples/errata/origins.json \
        --permit-secret-file tests/samples/errata/permit_secret.txt \
        --summary --text

The command line entry point is ``python -m errata_recon.cli`` with the
subcommands ``report``, ``resolve``, ``accept``, ``accept-entry``, ``issue``,
``reopen``, ``reissue``, ``reopen-reissue``, ``supersede``, ``apply`` and
``evidence``.
``report`` and ``evidence`` accept
``--page-map PAGE=workbook.xls``, ``--errata``, ``--permits``, ``--approvals``
and ``--origins``; run ``--help`` for the full list.

Design notes and limits:

* ``.xls`` reading is the only binary interaction; errata, permits, approvals
  and the issuance journal are UTF-8 text/JSONL so they diff and can be
  signed with HMAC.
* ``apply`` writes a *new* workbook and a manifest (the committed fixtures
  were built with ``xlwt``; the test suite skips that writer when ``xlwt`` is
  absent, and the CLI exits ``3`` with an install hint).
* the journal is append-only.  Re-sending the same approval is recorded as a
  ``reissued`` event, while the original ``accepted`` event stays the only
  acceptance for that approval/ticket/document identity.  A
  ``reopen-reissue`` issues the next version with the same acceptance.
