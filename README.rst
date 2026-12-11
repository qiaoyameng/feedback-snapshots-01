aiosqlite\: Sqlite for AsyncIO
==============================

.. image:: https://readthedocs.org/projects/aiosqlite/badge/?version=latest
   :target: https://aiosqlite.omnilib.dev/en/latest/?badge=latest
   :alt: Documentation Status
.. image:: https://img.shields.io/pypi/v/aiosqlite.svg
   :target: https://pypi.org/project/aiosqlite
   :alt: PyPI Release
.. image:: https://img.shields.io/badge/change-log-blue
   :target: https://github.com/omnilib/aiosqlite/blob/master/CHANGELOG.md
   :alt: Changelog
.. image:: https://img.shields.io/pypi/l/aiosqlite.svg
   :target: https://github.com/omnilib/aiosqlite/blob/master/LICENSE
   :alt: MIT Licensed

aiosqlite provides a friendly, async interface to sqlite databases.

It replicates the standard ``sqlite3`` module, but with async versions
of all the standard connection and cursor methods, plus context managers for
automatically closing connections and cursors:

.. code-block:: python

    async with aiosqlite.connect(...) as db:
        await db.execute("INSERT INTO some_table ...")
        await db.commit()

        async with db.execute("SELECT * FROM some_table") as cursor:
            async for row in cursor:
                ...

It can also be used in the traditional, procedural manner:

.. code-block:: python

    db = await aiosqlite.connect(...)
    cursor = await db.execute('SELECT * FROM some_table')
    row = await cursor.fetchone()
    rows = await cursor.fetchall()
    await cursor.close()
    await db.close()

aiosqlite also replicates most of the advanced features of ``sqlite3``:

.. code-block:: python

    async with aiosqlite.connect(...) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute('SELECT * FROM some_table') as cursor:
            async for row in cursor:
                value = row['column']

        await db.execute('INSERT INTO foo some_table')
        assert db.total_changes > 0


Install
-------

aiosqlite is compatible with Python 3.8 and newer.
You can install it from PyPI:

.. code-block:: console

    $ pip install aiosqlite


Details
-------

aiosqlite allows interaction with SQLite databases on the main AsyncIO event
loop without blocking execution of other coroutines while waiting for queries
or data fetches.  It does this by using a single, shared thread per connection.
This thread executes all actions within a shared request queue to prevent
overlapping actions.

Connection objects are proxies to the real connections, contain the shared
execution thread, and provide context managers to handle automatically closing
connections.  Cursors are similarly proxies to the real cursors, and provide
async iterators to query results.


Versioned quality reports
-------------------------

``aiosqlite.quality`` shows one safe way to change a measurement rule while old
exports are still running.  It keeps each rule under an immutable,
version-qualified SQL function and records the definition used by every row:

.. code-block:: python

    from aiosqlite.quality import QualityDesk

    async with aiosqlite.connect("quality.db") as db:
        desk = QualityDesk(db)
        await desk.install()

        await desk.register_publication("2026-Q1")
        await desk.add_rows(
            "2026-Q1",
            [
                ("a", "A", 6, "register:2026-Q1"),
                ("b", "B", 6, "issuer:half-unit"),
                ("c", "C", 6, None),
            ],
        )
        await desk.add_declarations(
            "2026-Q1",
            [
                ("A", "v1", "register", "carried forward"),
                ("B", "v2", "issuer", "half-unit declaration"),
            ],
        )
        await desk.publish("2026-Q1")

Both the current and the historical publication are materialized, so they
remain readable after closing and reopening the connection.  A source with two
different effective declarations is stored as ``conflict``; a source without a
declaration or required provenance is ``pending``.  Neither is ever reported as
a value.

An export that starts before a rule release can pin its read snapshot with
``async with desk.snapshot(...)``.  A legacy expression index can be handed over
in place with ``bind_legacy``/``rebuild_indexes`` or atomically with
``replace_declarations_atomically``.  ``desk.diagnose(publication)`` runs the
same query through the legacy index, a forced scan and the version-aware path;
the comparison, query plans and real rule calls distinguish an old connection
binding from stale index entries.  Run ``python examples/quality_handover.py``
for a complete, printable walkthrough.


License
-------

aiosqlite is copyright `Amethyst Reese <https://noswap.com>`_, and licensed under the
MIT license.  I am providing code in this repository to you under an open source
license.  This is my personal repository; the license you receive to my code
is from me and not from my employer. See the `LICENSE`_ file for details.

.. _LICENSE: https://github.com/omnilib/aiosqlite/blob/master/LICENSE
