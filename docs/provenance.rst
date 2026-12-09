Cell provenance and cent-accurate postings
==========================================

.. currentmodule:: xlrd

Two amounts that print identically are not necessarily stored identically.
A value such as ``12.30`` may be a four-byte compressed fixed-point
:class:`RK` cell, an eight-byte IEEE 754 double in a ``NUMBER`` cell, a member
of a ``MULRK`` record, or the cached result of a ``FORMULA`` record. Provenance
keeps those physical origins separate from the displayed value.

Enabling provenance
-------------------

Pass ``provenance=True`` to :func:`open_workbook`. The ordinary
:meth:`~xlrd.sheet.Sheet.cell_value` results are unchanged; each materialised
cell additionally gains a :class:`~xlrd.provenance.CellProvenance` record::

    book = xlrd.open_workbook("ticket.xls", provenance=True)
    sheet = book.sheet_by_index(0)
    origin = sheet.cell_provenance(rowx, colx)

Each origin records:

- ``record_name`` / ``record_code``: the physical BIFF record type
  (``NUMBER``, ``RK``, ``MULRK``, ``FORMULA``, ...).
- ``record_offset``: the record header's offset in the workbook stream;
  ``member_index`` / ``member_offset`` additionally locate a member inside a
  shared ``MULRK`` or ``MULBLANK`` record.
- ``storage``: how the value bytes are physically stored.
- ``display_source``: how the exposed Python value was derived from them.
- ``raw``: the exact value-bearing bytes.
- ``booked``: the amount rounded to warehouse cents.
- ``half_cent``: whether the exact binary quantity sits on a half-cent tie.
- ``verified``: ``False`` for blank/empty padding that cannot confirm a value.

Use :meth:`~xlrd.sheet.Sheet.decode_cell_from_bytes` to re-decode an amount
straight from the original bytes. A posting may change the displayed or booked
layer, but the amount and its tail difference can always return to their own
original bytes.

Banker's rounding
-----------------

Warehouse entries use two decimal places. Exact half-cent ties are resolved
with the banker's (half-to-even) rule of the transaction table via
:func:`~xlrd.provenance.bankers_round_2`. The exact binary quantity is used, so
a float that merely prints like a half cent is not treated as an exact tie.

Blank cells, empty padding and unverified columns
-------------------------------------------------

A single column whose physical records cannot confirm a legal value is marked
``verified=False``. xlrd never fills it with a blank style or copies the value
of a neighbouring compressed cell. ``BLANK`` / ``MULBLANK`` records and
record-less empty padding therefore carry ``booked=None``.

Sparse column materialisation
-----------------------------

A small audit of one column should not occupy the memory of every page and
column. Pass ``columns`` (and, for a large table, the few ``subtotal_rows``)::

    book = xlrd.open_workbook(
        "big.xls", provenance=True, columns=[3], subtotal_rows=[14])

Only cells in the target columns and the named subtotal rows are decoded and
materialised. Other columns remain readable and report an unverified empty
origin rather than raising; the size of the materialised cell arrays is tied
to the audit region, not to the whole workbook.

Ticket balancing
----------------

.. currentmodule:: xlrd.provenance

A :class:`Ticket` binds a group of rows to the signed net amount printed on the
whole ticket. Each row starts from its own banker's-rounded original bytes. A
cent make-up may only be applied to a verified physical cell whose row carries
an approving :class:`AdjustmentRule`, and each such cell moves by at most one
cent.

:meth:`Ticket.solve` returns the feasible posting with the minimum total
adjustment cost and records it in :attr:`Ticket.history`, so historical
postings still show the values actually entered. If every row is individually
valid but no group total satisfies the signed net,
:class:`TicketConflictError` names the conflicting ticket.
:meth:`Ticket.revert` posts the rows back to their own original bytes.
