Quality Confirmation Provenance Sample
=====================================

This sample models the reported incident: product ``A`` first receives an
automatic confirmation of 7 from measurement detail, later receives the same
value 7 from a human ticket, and separately has a durable manual request for 9
whose official transaction is rolled back.

Files
-----

``schema.sql``
    Source receipts, measurement lines, manual tickets, versioned official
    rows, and posting attempts.  All timestamp columns store ISO 8601 text.

``ledger.py``
    ``ConfirmationLedger`` writes each source receipt in its own transaction
    before any official posting.  A posting references exactly one receipt;
    inserting a replacement marks the previous official row superseded in the
    same transaction, so a rollback leaves the prior version untouched.

``scenario.py``
    Builds the four receipts and two current official rows, writes the
    statement artifact, then reopens both files and checks all totals.

Run it
------

.. code-block:: console

    $ python -m examples.quality_confirmation /tmp/quality-sample

The command creates ``quality-confirmation.sqlite`` and
``quality-confirmation.statement.json`` in the given directory and prints a
report.  Omit the directory to use a temporary one.

Expected official rows
----------------------

==========  =====  ==============  =========================
period      value  kind            issuer
==========  =====  ==============  =========================
``2026-10``    7    measurement     ``db:measurement-worker``
``2026-11``    7    manual          ``human:reviewer-zhang``
==========  =====  ==============  =========================

The two 7s are distinguishable only by following ``receipt_id`` back to the
source tables; the SQL trace alone cannot tell them apart.

Rolled-back inputs
------------------

``req-manual-9`` targets the same ``2026-11`` period as the current official
row.  The posting applies and is marked ``rolled_back`` in
``posting_attempt``; no ``official_confirmation`` row exists for it, and the
earlier manual 7 remains current.

``req-manual-savepoint-11`` is written from a second connection inside its own
savepoint and committed.  The official posting then applies inside a savepoint
on the main connection, but the outer transaction is rolled back.  The source
receipt remains queryable as ``not_posted``; the internal success recorded in
``posting_attempt`` is not treated as official.

Totals after reopening
----------------------

``statement`` is the sum of current official rows (14).  ``used`` is the sum of
the receipts those rows reference (14).  ``queryable`` is the sum of every
durable source receipt (34, including the 9 and 11 that were never posted).
``verify_artifact`` rebuilds the artifact and compares it with the file, so a
changed total or receipt set raises ``ArtifactMismatch``.

Regression tests
----------------

.. code-block:: console

    $ python -m unittest aiosqlite.tests.quality_confirmation

The tests also query the SQLite file with the standard library ``sqlite3``
module, so the official rows and source receipts can be checked without the
ledger code.
