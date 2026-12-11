
API Reference
=============

.. module:: aiosqlite

Connection
----------

.. autofunction:: connect

.. autoclass:: Connection
    :special-members: __aenter__, __aexit__, __await__

Cursors
-------

.. autoclass:: aiosqlite.cursor.Cursor
    :special-members: __aiter__, __anext__, __aenter__, __aexit__

Errors
------

.. autoexception:: Warning
    :members:

.. autoexception:: Error
    :members:

.. autoexception:: DatabaseError
    :members:

.. autoexception:: IntegrityError
    :members:

.. autoexception:: ProgrammingError
    :members:

.. autoexception:: OperationalError
    :members:

.. autoexception:: NotSupportedError
    :members:

Advanced
--------

.. autofunction:: register_adapter

.. autofunction:: register_converter

Versioned quality reports
-------------------------

.. autoclass:: aiosqlite.quality.RuleVersion
    :members:

.. autoclass:: aiosqlite.quality.RuleBook
    :members:

.. autoclass:: aiosqlite.quality.QualityDesk
    :members:

.. autoclass:: aiosqlite.quality.PublicationSnapshot
    :members:

.. autoclass:: aiosqlite.quality.ReportRow
    :members:

.. autoclass:: aiosqlite.quality.Diagnosis
    :members:

.. autofunction:: aiosqlite.quality.seed_reference_scenario

