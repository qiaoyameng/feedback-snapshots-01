.. _arrivals:

Business-hours arrival recovery
-------------------------------

``huey.contrib.arrivals`` handles the case where the hourly arrival job that
Huey triggers does not match every warehouse's business hours, and where a
consumer outage leaves real arrival slots uncovered.

The module keeps enough state to answer, without guesswork, "which slots were
actually missed?":

* a **versioned weekly calendar** per warehouse,
* **arrival confirmations** and **receipts** recorded per hourly slot,
* **formal gaps** for open slots with no confirmation or receipt,
* **gap assignments** that enqueue exactly one Huey task per real gap.

Everything is stored in Huey's key/value store under the queue name, so
multiple processes share the same view.

.. code-block:: python

    from huey import SqliteHuey
    from huey.contrib.arrivals import ArrivalOperations, BusinessCalendar

    huey = SqliteHuey('arrivals', utc=False)

    # Warehouse A closes Wednesdays. It is documented as closed, never
    # reported as a gap.
    calendar_a = BusinessCalendar()
    calendar_a.add_version('2026-01-01', {
        0: (9, 17), 1: (9, 17), 3: (9, 17), 4: (9, 17),
        2: (),  # Wednesday: closed
    }, label='a-2026')

    # Warehouse B used to close Wednesdays, but a temporary window was
    # approved effective this week only.
    calendar_b = BusinessCalendar()
    calendar_b.add_version('2026-11-01', {
        0: (9, 17), 1: (9, 17), 3: (9, 17), 4: (9, 17), 2: (),
    }, label='b-original')
    calendar_b.add_version('2026-12-14', {
        0: (9, 17), 1: (9, 17), 3: (9, 17), 4: (9, 17),
        2: ((14, 16),),  # Wednesday 14:00-16:00, end exclusive
    }, label='b-temporary-wednesday')

    ops_a = ArrivalOperations(huey, 'A', calendar_a)
    ops_b = ArrivalOperations(huey, 'B', calendar_b)

Weekdays are ``0=Monday .. 6=Sunday`` (or three-letter names such as
``'wed'``). A missing weekday or an empty tuple means the warehouse is closed
all day. ``end`` hours are exclusive, so ``14:00-16:00`` covers the 14:00 and
15:00 slots.

Recording receipts
^^^^^^^^^^^^^^^^^^

Receipts and confirmations are recorded against the hour they cover. The first
record wins; recording again never overwrites history.

.. code-block:: python

    ops_b.record_confirmation(datetime.datetime(2026, 12, 16, 14),
                              ref='confirmation-14')
    ops_b.record_receipt(datetime.datetime(2026, 12, 16, 14),
                         ref='receipt-14')

Recovering after an outage
^^^^^^^^^^^^^^^^^^^^^^^^^^

``recover()`` walks the open slots in a half-open window and formalizes each
uncovered slot as a gap. Each gap is assigned at most once and enqueues a
single Huey task. Existing confirmations and receipts are left untouched, and
closed days become documented **closures** rather than gaps.

.. code-block:: python

    start = datetime.datetime(2026, 12, 16)
    end = start + datetime.timedelta(days=1)
    report = ops_b.recover(start, end)

    [e['slot'].hour for e in report['gaps']]        # [15]
    [c['date'] for c in ops_a.recover(start, end)['closures']]
    # [date(2026, 12, 16)], with calendar_version 'a-2026'

The report contains:

* ``entries`` -- one record per open slot with ``state`` (``covered``,
  ``assigned``, ``resolved`` or ``gap``), the covering receipt, the formal gap
  and the calendar version/effective date that classified the slot.
* ``gaps`` -- entries still missing coverage.
* ``receipts`` -- the confirmation and receipt records for the window.
* ``formal_gaps`` -- persisted gap assignments.
* ``closures`` -- days the calendar documents as closed, with the version that
  documents them.

``work_log()`` returns the per-slot entries for a window, and ``handover()``
returns the complete report described above.

Gap tasks are named ``fill_arrival_gap_<warehouse>`` so several warehouses can
share one queue. When the task runs it records the actual receipt; recovery
never writes receipts, so re-running it cannot create fake arrivals in history.
The task's return value includes the gap id and whether it created the receipt.

.. code-block:: python

    task = huey.dequeue()
    huey.execute(task)
    # {'warehouse': 'B', 'slot': '2026-12-16T15:00:00',
    #  'gap_id': 'B:2026121615', 'receipt': {...}, 'receipt_created': True}

Calendar corrections are effective-dated
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

The calendar version is chosen by the **date of the slot being examined**, not
by "now". A correction added effective ``2026-12-14`` therefore applies to that
week's Wednesday and later, while the previous Wednesday remains classified by
the old version and is not backfilled. Published history is never rewritten.

Hourly checks
^^^^^^^^^^^^^

The normal hourly trigger can be registered as a periodic task:

.. code-block:: python

    ops_a.hourly_task()
    ops_b.hourly_task()

Each runs ``hourly()`` for the current hour. A closed day returns ``closed``
and does nothing; a covered hour returns ``covered`` and leaves the existing
record alone. An open, uncovered hour assigns the gap through the same
per-slot key as ``recover()``, so a recovery and the next hourly trigger racing
for the same hour create only one assignment. Healthy warehouses continue on
their original calendar.

.. code-block:: python

    ops_b.hourly(datetime.datetime(2026, 12, 16, 14))
    # {'state': 'covered', 'receipt': {'ref': 'confirmation-14', ...}, ...}

    ops_b.hourly(datetime.datetime(2026, 12, 16, 15))
    # {'state': 'assigned', 'assigned': True, 'gap': {...}, ...}
