.. _governance:

=============================
Scoped Governance of Autogenerate
=============================

Overview
========

When more than one team shares a database, plain autogenerate has two
failure modes:

* Two teams own same-named tables in different namespaces.  A run that
  does not know the team boundary will list the *other* team's table as a
  removal candidate and skip the local table that actually changed.
* The approval describing which namespaces a team may govern can be
  re-versioned while a report is being written.  A report then contains
  some candidates justified under the old approval and some under the new
  one, so two readers reconstruct a different governance scope.

The :mod:`alembic.ext.governance` extension removes both failures.  An
autogenerate review is bound to one immutable, versioned
:class:`~alembic.ext.governance.Grant`, runs inside that grant's scope,
and produces a checksummed :class:`~alembic.ext.governance.GovernanceReport`
in which every candidate carries its owner, the exact grant version, the
real reflected table structure and the scope it belongs to.

Concepts
========

.. autoclass:: alembic.ext.governance.AuthorizationScope
    :members:

.. autoclass:: alembic.ext.governance.Grant
    :members:

.. autoclass:: alembic.ext.governance.AuthorizationPin
    :members:

.. autoclass:: alembic.ext.governance.AuthorizationRegistry
    :members:

.. autoclass:: alembic.ext.governance.ScopeGate
    :members:

A registry is append-only and keeps *every* version of every grant.  Once
version *n* has produced a report, that record stays readable after
version *n + 1* is approved, so an old report can always be replayed
against the authorization that was in force at the time.

Producing a report
==================

Given a :class:`~sqlalchemy.schema.MetaData` describing the tables the
team owns and a live connection, register the team's grant and run one
scoped adjudication:

.. code-block:: python

    registry = AuthorizationRegistry()
    registry.register_grant(Grant(
        grant_id="payments",
        version=1,
        scope=AuthorizationScope(
            owner="payments-team",
            namespaces=frozenset({None, "payments"}),
        ),
        issued_at="2026-12-01T00:00:00Z",
    ))
    registry.freeze()

    with engine.connect() as connection:
        context = MigrationContext.configure(
            connection=connection,
            opts={"target_metadata": target_metadata},
        )
        gate = ScopeGate(registry.get_grant("payments", 1))
        report, review, upgrade_ops = adjudicate(
            context, gate, target_metadata
        )

The other team's same-named table never appears as a removal candidate,
and the local table's real change does.  Each
:class:`~alembic.ext.governance.CandidateAction` records:

* ``owner`` - the team that owns the object;
* ``authorization`` - the grant id, version and content digest in force;
* ``snapshot_checksum`` / ``table_checksum`` - the exact reflected
  structure the decision was made on;
* ``structural_signature`` - the reflected columns and the requested change.

One report, one scope
=====================

A report that emits real migration actions may apply only one approved
scope.  :class:`~alembic.ext.governance.MigrationGuard` enforces this:

.. autoclass:: alembic.ext.governance.MigrationGuard
    :members:

If an operation targets a namespace outside the report's grant, or the
report itself mixes grant versions, the guard raises
:class:`~alembic.ext.governance.MixedScopeError` before any DDL is issued.
Objects the team legitimately owns remain fully migratable; only foreign
scope is blocked.

Replaying an old report
=======================

Reports are plain checksummed JSON.  Persist one with
:func:`~alembic.ext.governance.write_report`, restore it with
:func:`~alembic.ext.governance.load_report`, and either verify its
internal consistency offline or rerun it against the live database:

.. autoclass:: alembic.ext.governance.GovernanceReport
    :members:

.. autofunction:: alembic.ext.governance.replay_against_database

.. autofunction:: alembic.ext.governance.verify_historical_report

The pinned grant version is re-resolved and its digest checked, and the
whole adjudication is rerun.  Any drift in authorization or reflected
structure raises :class:`~alembic.ext.governance.ReportReplayError` with
the first divergent checksum, so an old report can be reviewed against
the results obtained when it was written.

Reflection cost
===============

A governed review reflects only the namespaces its grant covers and
reuses one cached inspector for both the snapshot and autogenerate; the
autogenerate pass itself issues no additional SQL.  The report's
``reflection`` block records the measured calls and SQL round trips and
an extrapolated full-database comparison:

* ``calls`` / ``sql_round_trips`` - what the scoped review actually did;
* ``full_review_call_estimate`` / ``full_review_sql_estimate`` - what an
  unscoped review of every table would cost;
* ``ratio_vs_full_review`` / ``sql_ratio_vs_full_review`` - the fraction.

On a database of several dozen namespaces and hundreds of tables, a
single-namespace change stays well below a quarter of the full review's
reflection, because the per-table structural cost is paid only for the
tables inside the one authorization being changed.

Reference
=========

.. automodule:: alembic.ext.governance
    :members:
    :exclude-members: GovernanceError

.. autoclass:: alembic.ext.governance.GovernanceError
    :members:

.. autoclass:: alembic.ext.governance.SchemaSnapshot
    :members:

.. autoclass:: alembic.ext.governance.TableEvidence
    :members:
