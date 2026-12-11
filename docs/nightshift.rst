Night-shift publication
========================

``nightshift`` is a small, self-contained workflow built on top of Huey.  It
models one operational fact: for a day and a set of work areas there is at most
one night-shift table *per parent edition*.  The same parent edition may be
produced by the scheduler, re-run by a supervisor, or both at almost the same
moment.

The package does not add anything to Huey's core; it uses Huey to run the
subjobs and keeps the durable workflow state in its own SQLite ledger.

Why a separate ledger
---------------------

Huey's result store is intentionally read-once.  That makes it a poor fit for a
workflow that must answer, after a restart, which trigger published and which
received a receipt for the same publication.  ``NightshiftStore`` records
editions, subjob results, trigger runs, receipts, publications and an append-only
event log in one database.  Publication is a single transactional insert guarded
by a unique index on ``(day, parent_edition_id)``, so the exactly-once rule does
not depend on task timing.

Concepts
--------

``Edition``
    One area's input and result for the day, identified by ``edition_id`` and
    an ``input_fingerprint``.  An edition with ``records=None`` is defined but
    its artifact is not readable yet.

``Subjob``
    The verified output for one area.  It stores the records' SHA-256, the
    source edition and input fingerprint, the run that fetched it, and whether
    the read succeeded.  A subjob is reusable only when day, area, edition and
    input fingerprint all match and the result is complete.

``Parent edition``
    The set of area slots that make up one version of the night-shift table.
    The scheduled path and the manual path may point at different parent
    editions on the same day; each parent edition publishes at most once.

``Trigger run``
    One attempt by ``scheduled`` or ``manual``.  Every run records its trigger,
    status and the subjob receipts it produced.

Behaviour
---------

Isolation
    Areas are resolved independently.  If the East artifact is unreadable, the
    run is blocked and names ``east`` as missing, but the West subjob is still
    fetched or reused, and no previously published report is written to,
    deleted or rewritten.

Reuse
    A trigger adopts an existing subjob only when it was verified against the
    same edition and the same input fingerprint.  A new East comparison table is
    therefore fetched again, while the untouched West subjob is reused.  A
    partial or mismatched previous attempt is never adopted.

Publish once
    Two triggers may both reach the commit point.  Both receive a receipt, but
    the unique publication index means exactly one wins.  The loser records a
    ``reused`` receipt pointing at the same ``publication_id`` and does not run
    the already-accurate result again.

Restart audit
    ``NightshiftService.rerun_receipt(day, parent_edition_id)`` reads only
    durable state.  It returns the publication, the run and trigger that
    published it, and one entry per participating trigger showing whether it
    published or reused the same publication, plus the sub-artifacts it adopted.

Quick start
-----------

.. code-block:: python

    from huey import SqliteHuey
    from nightshift import (EditionSlot, NightshiftService, NightshiftStore)
    from nightshift.tasks import register_tasks

    store = NightshiftStore('/var/lib/app/nightshift.sqlite')
    service = NightshiftService(store)
    huey = SqliteHuey('night-shift', filename='/var/lib/app/huey.db')

    service.register_edition('E-1', '2026-12-12', 'east', 'east-input',
                             east_records)
    service.register_edition('W-1', '2026-12-12', 'west', 'west-input',
                             west_records)
    service.define_parent(
        'P-1', '2026-12-12', 'night-shift-v1',
        [EditionSlot('east', 'E-1', 'east-input'),
         EditionSlot('west', 'W-1', 'west-input')])

    tasks = register_tasks(huey, service)

    # A periodic task (23:00 by default) enqueues the scheduled path with no
    # arguments; it resolves today and the newest parent edition itself.
    tasks.scheduled_night_table_tick()

    # Or enqueue explicitly for a known day/edition.
    scheduled = tasks.scheduled_night_table('2026-12-12', 'P-1')

    # The supervisor's manual re-run enqueues the same parent edition.
    manual = tasks.manual_night_table('2026-12-12', 'P-1')

The two results share one ``publication_id``.  Exactly one reports
``published=True``; the other reports ``reused=True``.  Both payloads contain
their own ``publish_receipt``.

Reading an artifact that is not ready
-------------------------------------

Supply a reader per area when the artifact is not the edition's inline
``records``:

.. code-block:: python

    from nightshift import EditionUnreadable

    def read_east(edition):
        try:
            return load_partial_artifact(edition.edition_id)
        except FileNotFoundError as exc:
            raise EditionUnreadable(str(exc))

    service.set_reader('east', read_east)

A reader that raises ``EditionUnreadable`` (or any exception) marks only that
area unreadable.  The run is blocked, the receipt lists the missing area, and a
later run may try again once the artifact is readable.

Audit after a restart
---------------------

.. code-block:: python

    audit = NightshiftService(NightshiftStore(path)).rerun_receipt(
        '2026-12-12', 'P-1')
    audit['published_by_trigger']   # 'scheduled' or 'manual'
    audit['publication']['publication_id']
    for item in audit['triggers']:
        item['trigger'], item['published_by_this_run'], \
            item['reused_same_publication']

``old_reports(day)`` returns every parent table published for the day, oldest
first, so the scheduled old version remains independently readable even after a
newer parent edition is published.

Demo
----

.. code-block:: shell

    python -m nightshift.demo --out /tmp/nightshift-demo

The demo runs a real Huey consumer against a shared SQLite ledger.  It publishes
the old table, runs the new edition with a new East table and reused West
output, then runs a manual attempt whose East artifact is unreadable.  It writes
JSON artifacts under ``--out``, including the post-restart audit, and prints
which trigger published and which reused.
