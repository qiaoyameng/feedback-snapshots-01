.. _shift-ledger:

Shift Ledger
============

.. module:: playhouse.shift_ledger

``playhouse.shift_ledger`` ingests time facts from two inputs into one Peewee
schema and aggregates them by business date:

* A legacy CSV that supplies the **business date** directly.
* A site form that supplies a **local wall clock**, optionally with a UTC
  offset.

Site facts are resolved to an actual UTC instant, then placed in the shift
whose opening boundary contains that instant.  Shift rules are versioned, so a
late rule correction can be re-applied retroactively.

.. contents:: On this page
   :local:
   :depth: 1


Schema
------

The module exposes ordinary Peewee models bound to a ``DatabaseProxy``:

* ``Site`` -- a site code and its IANA timezone.
* ``ShiftRuleVersion`` -- a site, version, effective business date, local
  wall-clock boundary, and timezone.
* ``TimeFact`` -- a CSV or site entry, its raw local evidence, actual UTC
  instant, business date, basis, and governing rules.
* ``FactResolution`` -- each review action that resolved a pending entry.
* ``LedgerAudit`` -- an append-only audit log of ingestion and recomputation.

``TimeFact.business_date_basis`` is the key field:

.. list-table::
   :header-rows: 1

   * - Basis
     - Meaning
   * - ``csv_business_date``
     - The CSV supplied the business date.
   * - ``confirmed_business_date``
     - A reviewer supplied the business date.
   * - ``rule_boundary``
     - Derived from an actual instant and a versioned shift rule.

Only ``rule_boundary`` facts participate in rule-driven recomputation.

Setup
-----

.. code-block:: python

   from peewee import SqliteDatabase
   from playhouse import shift_ledger

   db = SqliteDatabase('shifts.db')
   shift_ledger.init(db)

   site = shift_ledger.ensure_site('nyc', 'America/New_York')
   shift_ledger.add_shift_rule(site, '2026-01-01', '01:45')

A rule applies from its ``effective_from`` business date onward, until a later
version supersedes it.  A shift opens at the boundary for its business date and
closes at the actual opening boundary of the next business date, so moving a
boundary also moves the close of the preceding shift.

Site entries
------------

.. function:: ingest_site_entry(site, local, utc_offset=None, confirmed_business_date=None, wall_date=None, source_ref=None, quantity=1, note=None, raw_payload=None)

   Ingest a local wall clock.  ``local`` may be a naive or aware
   ``datetime``, a ``time`` plus ``wall_date``, or an ISO-8601 string.

   On a fall-back day the same wall clock occurs twice.  Supply the UTC offset
   to choose the actual instant::

       before = ingest_site_entry(site, '2026-11-01 01:30',
                                  utc_offset='-04:00')   # 05:30 UTC
       after = ingest_site_entry(site, '2026-11-01 01:30',
                                 utc_offset='-05:00')    # 06:30 UTC

   With the ``01:45`` boundary above, ``before`` belongs to 2026-10-31 and
   ``after`` to 2026-11-01.  An offset that does not describe the submitted
   wall clock is rejected rather than silently normalized.

   Without an offset, an ambiguous wall clock is stored as ``pending`` with
   reason ``ambiguous_wall_clock``.  It keeps both candidate instants and is
   excluded from the active summary until reviewed.

   ``confirmed_business_date`` records a reviewed business date instead; such
   a fact is never moved by a later rule revision.

   The submitted precision is preserved in ``source_precision`` and
   ``actual_precision`` (``minute``, ``second``, or ``microsecond``).

Legacy CSV
----------

.. function:: ingest_csv(source, encoding='utf8')

   Ingest a CSV path, file object, or CSV text with a ``business_date``
   column.  Optional columns are ``site_code``, ``quantity`` and
   ``source_ref``.  These rows are stored at day precision with basis
   ``csv_business_date``; their business date is never derived from a rule.

Reviews
-------

.. function:: confirm_fact(fact, business_date=None, utc_offset=None, note=None, quantity=None)

   Resolve a pending entry.  Supplying ``utc_offset`` recomputes the actual
   instant and shift placement; supplying ``business_date`` marks the fact as
   ``confirmed_business_date``.  Every review is recorded in
   ``FactResolution`` and ``LedgerAudit``.

Rule revisions
--------------

.. function:: revise_shift_rule(site, effective_from, boundary, note=None, recompute=True, tz_name=None)

   Append a new rule version and recompute affected facts.  The timezone is
   carried forward from the preceding rule; a revision that changes it is
   rejected.

   Only active, complete facts with basis ``rule_boundary`` are scanned.  CSV
   and reviewed facts are untouched, and a fact is only saved if its business
   date, governing rule, or shift window actually changed.

Aggregation
-----------

.. function:: summary(site=None, business_date=None)

   Active facts grouped by business date and basis, with fact count and summed
   quantity.  Pending facts are excluded.

.. function:: legacy_report(site=None, business_date=None)

   The original day-precision report, restricted to CSV-supplied business
   dates.  Rule revisions never change its output.

.. function:: actual_rows(site=None, business_date=None)

   Active facts that have an actual UTC instant, ordered by that instant.

.. function:: basis_evidence(fact)

   Return the preserved raw input, precision, offsets, actual instant,
   business date and basis, governing open/close rules, candidate instants, and
   review history for one fact.

.. function:: pending_items(site=None)

   Entries awaiting review, along with their pending reason.

Example
-------

.. code-block:: python

   from playhouse import shift_ledger as sl

   db = sl.init(SqliteDatabase(':memory:'))
   site = sl.ensure_site('nyc', 'America/New_York')
   sl.add_shift_rule(site, '2026-01-01', '01:45')

   a = sl.ingest_site_entry(site, '2026-11-01 01:30', utc_offset='-04:00')
   b = sl.ingest_site_entry(site, '2026-11-01 01:30', utc_offset='-05:00')
   c = sl.ingest_site_entry(site, '2026-11-01 01:30')
   sl.ingest_csv('business_date,quantity\n2026-11-01,1\n')

   # a -> 2026-10-31, b -> 2026-11-01, c -> pending.

   rule, changes = sl.revise_shift_rule(site, '2026-11-01', '02:15')
   # a and b move to 2026-10-31; the CSV row stays on 2026-11-01.

   sl.confirm_fact(c, utc_offset='-05:00')
   # c joins 2026-10-31 under the revised boundary.
