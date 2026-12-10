Generated BIFF8 fixtures
=======================

`inspection_a_v1.xls` and `inspection_b_v1.xls` are written by
`_write_fixture.py`.  They contain the same palette indexes 10/11 carrying
different RGB values (red/green in A, blue/yellow in B), a note fill at index
40, and written statuses in column A.  Regenerate with:

    .venv/bin/python tests/samples/generated/_write_fixture.py
