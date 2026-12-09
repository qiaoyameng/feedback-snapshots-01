"""Tests for the scoped governance extension (``alembic.ext.governance``).

These tests run on SQLite.  Cross-namespace cases use ``ATTACH DATABASE``
so that two teams can own same-named tables in different namespaces,
mirroring the production failure the extension is built to prevent.
"""

from __future__ import annotations

import json

import pytest
from sqlalchemy import Column
from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy import Integer
from sqlalchemy import MetaData
from sqlalchemy import String
from sqlalchemy import Table
from sqlalchemy import text

from alembic.ext.governance import (
    AuthorizationPin,
    AuthorizationRegistry,
    AuthorizationScope,
    GovernanceError,
    Grant,
    InvalidAuthorizationError,
    MixedScopeError,
    MigrationGuard,
    ReportReplayError,
    ScopeGate,
    UnknownGrantError,
    adjudicate,
    load_report,
    reflect_governed_scope,
    report_from_dict,
    replay_against_database,
    verify_historical_report,
    write_report,
)
from alembic.ext.governance.adjudication import run_scoped_autogenerate
from alembic.migration import MigrationContext
from alembic.operations import ops
from alembic.testing import TestBase


# ---------------------------------------------------------------------------
# fixtures / helpers
# ---------------------------------------------------------------------------


def _grant(grant_id="team-a", version=1, namespaces=(None,), owner="team-a"):
    return Grant(
        grant_id=grant_id,
        version=version,
        scope=AuthorizationScope(
            owner=owner, namespaces=frozenset(namespaces)
        ),
        issued_at=f"2026-12-0{version}T00:00:00Z",
    )


def _registry_with(*grants, freeze=True):
    registry = AuthorizationRegistry()
    for grant in grants:
        registry.register_grant(grant)
    if freeze:
        registry.freeze()
    return registry


@pytest.fixture
def cross_schema_engine():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("ATTACH DATABASE ':memory:' AS team_b"))
        # both teams own a same-named fact table, with different structure
        conn.execute(
            text(
                "CREATE TABLE fact_sales("
                "id integer primary key, amount integer)"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE team_b.fact_sales("
                "id integer primary key, amount text)"
            )
        )
        conn.execute(
            text("CREATE TABLE team_b.b_only(id integer primary key)")
        )
    yield engine
    engine.dispose()


def _team_a_metadata():
    metadata = MetaData()
    Table(
        "fact_sales",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("amount", Integer),
        Column("region", String(20)),
    )
    return metadata


def _context(engine, metadata):
    connection = engine.connect()
    context = MigrationContext.configure(
        connection=connection, opts={"target_metadata": metadata}
    )
    return context, connection


# ---------------------------------------------------------------------------
# authorization registry
# ---------------------------------------------------------------------------


class AuthorizationRegistryTest(TestBase):
    def test_grant_digest_is_content_addressed(self):
        grant = _grant()
        assert len(grant.digest) == 64
        assert grant.digest == _grant().digest

    def test_digest_changes_when_scope_changes(self):
        v1 = _grant(version=1)
        v2 = _grant(version=2, namespaces=(None, "extra"))
        assert v1.digest != v2.digest

    def test_versions_must_be_monotonic(self):
        registry = AuthorizationRegistry()
        registry.register_grant(_grant(version=1))
        with pytest.raises(InvalidAuthorizationError):
            registry.register_grant(_grant(version=3))

    def test_first_version_must_be_one(self):
        registry = AuthorizationRegistry()
        with pytest.raises(InvalidAuthorizationError):
            registry.register_grant(_grant(version=2))

    def test_identical_reregistration_is_idempotent(self):
        registry = AuthorizationRegistry()
        registry.register_grant(_grant(version=1))
        registry.register_grant(_grant(version=1))
        assert registry.versions("team-a") == (1,)

    def test_conflicting_reregistration_rejected(self):
        registry = AuthorizationRegistry()
        registry.register_grant(_grant(version=1))
        conflicting = Grant(
            grant_id="team-a",
            version=1,
            scope=AuthorizationScope(
                owner="team-a", namespaces=frozenset({"other"})
            ),
            issued_at="2026-12-01T00:00:00Z",
        )
        with pytest.raises(InvalidAuthorizationError):
            registry.register_grant(conflicting)

    def test_frozen_registry_rejects_new_grants(self):
        registry = _registry_with(_grant(version=1))
        with pytest.raises(InvalidAuthorizationError):
            registry.register_grant(_grant(version=2))

    def test_unknown_grant_and_version(self):
        registry = _registry_with(_grant(version=1))
        with pytest.raises(UnknownGrantError):
            registry.get_grant("missing", 1)
        with pytest.raises(UnknownGrantError):
            registry.get_grant("team-a", 9)

    def test_pin_resolution_detects_digest_drift(self):
        registry = _registry_with(_grant(version=1))
        good = AuthorizationPin.for_grant(registry.get_grant("team-a", 1))
        assert registry.resolve(good).grant_id == "team-a"
        tampered = AuthorizationPin(good.grant_id, good.version, "0" * 64)
        with pytest.raises(InvalidAuthorizationError):
            registry.resolve(tampered)

    def test_invalid_scope_rejected(self):
        with pytest.raises(InvalidAuthorizationError):
            AuthorizationScope(owner="", namespaces=frozenset({None}))
        with pytest.raises(InvalidAuthorizationError):
            AuthorizationScope(owner="x", namespaces=frozenset())

    def test_keeps_historical_versions_after_new_approval(self):
        registry = AuthorizationRegistry()
        registry.register_grant(_grant(version=1))
        registry.register_grant(_grant(version=2, namespaces=(None, "extra")))
        registry.freeze()
        assert registry.versions("team-a") == (1, 2)
        assert registry.latest_version("team-a") == 2
        # the old approval remains readable forever
        assert registry.get_grant("team-a", 1).version == 1


# ---------------------------------------------------------------------------
# scope gate
# ---------------------------------------------------------------------------


class ScopeGateTest(TestBase):
    def test_schema_filter_keeps_only_covered_namespaces(self):
        gate = ScopeGate(_grant(namespaces=(None, "team_a")))
        assert gate.include_name(None, "schema", {}) is True
        assert gate.include_name("team_a", "schema", {}) is True
        assert gate.include_name("team_b", "schema", {}) is False

    def test_table_filter_uses_parent_schema(self):
        gate = ScopeGate(_grant(namespaces=(None,)))
        assert gate.include_name("fact_sales", "table", {"schema_name": None})
        assert not gate.include_name(
            "fact_sales", "table", {"schema_name": "team_b"}
        )

    def test_same_named_tables_are_distinguished_by_namespace(self):
        gate_a = ScopeGate(_grant(owner="team-a", namespaces=(None,)))
        gate_b = ScopeGate(
            _grant(
                grant_id="team-b",
                owner="team-b",
                namespaces=("team_b",),
            )
        )
        assert gate_a.covers_namespace(None)
        assert not gate_a.covers_namespace("team_b")
        assert gate_b.covers_namespace("team_b")
        assert not gate_b.covers_namespace(None)

    def test_object_filter_follows_table_schema(self, cross_schema_engine):
        metadata = MetaData()
        local = Table("fact_sales", metadata, Column("id", Integer))
        gate = ScopeGate(_grant(namespaces=(None,)))
        assert gate.include_object(local, "fact_sales", "table", False, None)
        foreign_metadata = MetaData()
        foreign = Table(
            "fact_sales",
            foreign_metadata,
            Column("id", Integer),
            schema="team_b",
        )
        assert not gate.include_object(
            foreign, "fact_sales", "table", True, None
        )


# ---------------------------------------------------------------------------
# snapshot
# ---------------------------------------------------------------------------


class SnapshotTest(TestBase):
    def test_snapshot_reflects_only_covered_namespace(
        self, cross_schema_engine
    ):
        metadata = _team_a_metadata()
        context, connection = _context(cross_schema_engine, metadata)
        gate = ScopeGate(_grant(namespaces=(None,)))
        review = reflect_governed_scope(context, gate)
        try:
            keys = review.snapshot.table_keys
            assert keys == ((None, "fact_sales"),)
            evidence = review.snapshot.evidence_for(None, "fact_sales")
            assert evidence.owner == "team-a"
            assert [column[0] for column in evidence.columns] == [
                "id",
                "amount",
            ]
            # team_b's table is observed for counts but not evidenced
            assert review.snapshot.table_counts["team_b"] == 2
        finally:
            connection.close()

    def test_snapshot_checksum_is_stable(self, cross_schema_engine):
        metadata = _team_a_metadata()
        context, connection = _context(cross_schema_engine, metadata)
        gate = ScopeGate(_grant(namespaces=(None,)))
        try:
            first = reflect_governed_scope(context, gate).snapshot.checksum
            second = reflect_governed_scope(context, gate).snapshot.checksum
            assert first == second
        finally:
            connection.close()

    def test_snapshot_records_reflection_budget(self, cross_schema_engine):
        metadata = _team_a_metadata()
        context, connection = _context(cross_schema_engine, metadata)
        gate = ScopeGate(_grant(namespaces=(None,)))
        try:
            snapshot = reflect_governed_scope(context, gate).snapshot
            assert snapshot.reflection_calls > 0
            assert snapshot.reflection_sql_round_trips > 0
            assert snapshot.structural_sql_round_trips >= 0
            assert (
                snapshot.full_review_sql_estimate
                >= snapshot.reflection_sql_round_trips
            )
            assert 0.0 <= snapshot.sql_ratio <= 1.0
        finally:
            connection.close()


# ---------------------------------------------------------------------------
# adjudication: the headline governance failures
# ---------------------------------------------------------------------------


class AdjudicationTest(TestBase):
    def test_foreign_same_named_table_not_offered_for_removal(
        self, cross_schema_engine
    ):
        metadata = _team_a_metadata()
        context, connection = _context(cross_schema_engine, metadata)
        gate = ScopeGate(_grant(namespaces=(None,)))
        try:
            report, _review, upgrade_ops = adjudicate(context, gate, metadata)
            targets = {
                (candidate.schema, candidate.table_name)
                for candidate in report.candidates
            }
            # team_b.fact_sales must never appear as a removal
            assert ("team_b", "fact_sales") not in targets
            assert ("team_b", "b_only") not in targets
            # the local same-named table's real change IS reported
            assert (None, "fact_sales") in targets
            diffs = upgrade_ops.as_diffs()
            assert not any(
                diff[0] == "remove_table"
                and getattr(diff[1], "schema", None) == "team_b"
                for diff in diffs
            )
        finally:
            connection.close()

    def test_every_candidate_carries_full_provenance(
        self, cross_schema_engine
    ):
        metadata = _team_a_metadata()
        context, connection = _context(cross_schema_engine, metadata)
        gate = ScopeGate(_grant(namespaces=(None,)))
        try:
            report, _review, _ops = adjudicate(context, gate, metadata)
            assert report.candidates
            grant = gate.grant
            for candidate in report.candidates:
                assert candidate.owner == "team-a"
                assert candidate.authorization == AuthorizationPin.for_grant(
                    grant
                )
                assert candidate.snapshot_checksum
                assert candidate.table_checksum
                assert candidate.structural_signature["reflected_columns"]
                assert candidate.decision == "in_scope"
        finally:
            connection.close()

    def test_one_report_never_mixes_authorization_versions(
        self, cross_schema_engine
    ):
        metadata = _team_a_metadata()
        registry = AuthorizationRegistry()
        registry.register_grant(_grant(version=1))
        registry.register_grant(
            _grant(version=2, namespaces=(None, "team_a"))
        )
        registry.freeze()
        context, connection = _context(cross_schema_engine, metadata)
        try:
            for version in (1, 2):
                gate = ScopeGate(registry.get_grant("team-a", version))
                report, _review, _ops = adjudicate(
                    context, gate, metadata
                )
                pins = {
                    candidate.authorization for candidate in report.candidates
                }
                assert pins == {AuthorizationPin.for_grant(gate.grant)}
        finally:
            connection.close()

    def test_local_change_uses_real_reflected_structure(
        self, cross_schema_engine
    ):
        metadata = _team_a_metadata()
        context, connection = _context(cross_schema_engine, metadata)
        gate = ScopeGate(_grant(namespaces=(None,)))
        try:
            report, _review, _ops = adjudicate(context, gate, metadata)
            add_column = next(
                candidate
                for candidate in report.candidates
                if candidate.kind == "add_column"
            )
            assert add_column.object_name == "region"
            reflected = add_column.structural_signature["reflected_columns"]
            # evidence shows the real DB columns, not the target metadata
            assert [column["name"] for column in reflected] == [
                "id",
                "amount",
            ]
        finally:
            connection.close()

    def test_foreign_namespace_create_table_is_filtered(
        self, cross_schema_engine
    ):
        # the target metadata mistakenly describes a table in the other
        # team's namespace; a scoped run must never emit it as add_table
        metadata = _team_a_metadata()
        Table(
            "new_foreign_table",
            metadata,
            Column("id", Integer, primary_key=True),
            schema="team_b",
        )
        context, connection = _context(cross_schema_engine, metadata)
        gate = ScopeGate(_grant(namespaces=(None,)))
        try:
            report, _review, upgrade_ops = adjudicate(
                context, gate, metadata
            )
            schemas = {candidate.schema for candidate in report.candidates}
            assert "team_b" not in schemas
            assert not any(
                diff[0] == "add_table"
                and getattr(diff[1], "schema", None) == "team_b"
                for diff in upgrade_ops.as_diffs()
            )
        finally:
            connection.close()


# ---------------------------------------------------------------------------
# single-scope enforcement
# ---------------------------------------------------------------------------


class MigrationGuardTest(TestBase):
    def _report(self, cross_schema_engine):
        metadata = _team_a_metadata()
        context, connection = _context(cross_schema_engine, metadata)
        gate = ScopeGate(_grant(namespaces=(None,)))
        report, review, upgrade_ops = adjudicate(context, gate, metadata)
        return report, gate, upgrade_ops, connection

    def test_accepts_in_scope_stream(self, cross_schema_engine):
        report, gate, upgrade_ops, connection = self._report(
            cross_schema_engine
        )
        try:
            guard = MigrationGuard(report, gate)
            guard.assert_single_scope()
            guard.inspect_upgrade_ops(upgrade_ops)
        finally:
            connection.close()

    def test_rejects_foreign_namespace_drop(self, cross_schema_engine):
        report, gate, _upgrade_ops, connection = self._report(
            cross_schema_engine
        )
        try:
            guard = MigrationGuard(report, gate)
            foreign_drop = ops.UpgradeOps(
                ops=[
                    ops.DropTableOp(
                        "fact_sales", schema="team_b"
                    )
                ]
            )
            with pytest.raises(MixedScopeError):
                guard.inspect_upgrade_ops(foreign_drop)
        finally:
            connection.close()

    def test_gate_pin_must_match_report(self, cross_schema_engine):
        report, _gate, _ops, connection = self._report(cross_schema_engine)
        try:
            other = ScopeGate(
                _grant(grant_id="team-b", namespaces=("team_b",))
            )
            with pytest.raises(MixedScopeError):
                MigrationGuard(report, other)
        finally:
            connection.close()

    def test_rejects_in_scope_table_without_report_candidate(
        self, cross_schema_engine
    ):
        report, gate, _upgrade_ops, connection = self._report(
            cross_schema_engine
        )
        try:
            guard = MigrationGuard(report, gate)
            # inside the owned namespace, but the report never adjudicated
            # this table, so it must not ride along on the report
            ungoverned = ops.UpgradeOps(
                ops=[ops.DropTableOp("unadjudicated_table", schema=None)]
            )
            with pytest.raises(MixedScopeError):
                guard.inspect_upgrade_ops(ungoverned)
        finally:
            connection.close()

    def test_empty_report_emits_no_operations(
        self, cross_schema_engine
    ):
        report, gate, _upgrade_ops, connection = self._report(
            cross_schema_engine
        )
        try:
            object.__setattr__(report, "candidates", ())
            guard = MigrationGuard(report, gate)
            guard.assert_single_scope()
            stray = ops.UpgradeOps(
                ops=[ops.DropTableOp("anything", schema=None)]
            )
            with pytest.raises(MixedScopeError):
                guard.inspect_upgrade_ops(stray)
            # an empty stream is itself acceptable
            guard.inspect_upgrade_ops(ops.UpgradeOps(ops=[]))
        finally:
            connection.close()

    def test_report_with_rejected_cannot_be_enforced(
        self, cross_schema_engine
    ):
        report, gate, _ops, connection = self._report(cross_schema_engine)
        try:
            object.__setattr__(
                report,
                "candidates",
                report.candidates
                + (
                    _make_rejected_candidate(gate),
                ),
            )
            guard = MigrationGuard(report, gate)
            with pytest.raises(MixedScopeError):
                guard.assert_single_scope()
        finally:
            connection.close()


def _make_rejected_candidate(gate):
    from alembic.ext.governance.adjudication import (
        OUT_OF_SCOPE,
        CandidateAction,
    )

    return CandidateAction(
        kind="remove_table",
        schema="team_b",
        table_name="fact_sales",
        object_name="fact_sales",
        owner=gate.owner,
        decision=OUT_OF_SCOPE,
        reason="outside scope",
        authorization=gate.pin,
        snapshot_checksum="x",
        table_checksum=None,
        structural_signature={},
        candidate_checksum="y",
    )


# ---------------------------------------------------------------------------
# serialization, tamper detection and replay
# ---------------------------------------------------------------------------


class ReportPersistenceTest(TestBase):
    def test_round_trip_preserves_checksum(self, cross_schema_engine):
        metadata = _team_a_metadata()
        context, connection = _context(cross_schema_engine, metadata)
        gate = ScopeGate(_grant(namespaces=(None,)))
        try:
            report, _review, _ops = adjudicate(context, gate, metadata)
            restored = report_from_dict(json.loads(report.to_json()))
            assert restored.report_checksum == report.report_checksum
            verify_historical_report(restored)
        finally:
            connection.close()

    def test_write_and_load_report_file(
        self, cross_schema_engine, tmp_path
    ):
        metadata = _team_a_metadata()
        context, connection = _context(cross_schema_engine, metadata)
        gate = ScopeGate(_grant(namespaces=(None,)))
        path = tmp_path / "governance-report.json"
        try:
            report, _review, _ops = adjudicate(context, gate, metadata)
            write_report(report, str(path))
            loaded = load_report(str(path))
            assert loaded.report_checksum == report.report_checksum
            assert loaded.authorization == report.authorization
            assert len(loaded.candidates) == len(report.candidates)
        finally:
            connection.close()

    def test_report_is_deterministic_for_same_grant_and_structure(
        self, cross_schema_engine
    ):
        metadata = _team_a_metadata()
        gate = ScopeGate(_grant(namespaces=(None,)))
        context_one, connection_one = _context(cross_schema_engine, metadata)
        try:
            first, _r1, _o1 = adjudicate(context_one, gate, metadata)
        finally:
            connection_one.close()
        context_two, connection_two = _context(cross_schema_engine, metadata)
        try:
            second, _r2, _o2 = adjudicate(context_two, gate, metadata)
        finally:
            connection_two.close()
        # checksums ignore the wall-clock capture timestamp
        assert first.report_checksum == second.report_checksum
        assert first.snapshot_checksum == second.snapshot_checksum
        assert [c.candidate_checksum for c in first.candidates] == [
            c.candidate_checksum for c in second.candidates
        ]

    def test_tampered_report_is_rejected(self, cross_schema_engine):
        metadata = _team_a_metadata()
        context, connection = _context(cross_schema_engine, metadata)
        gate = ScopeGate(_grant(namespaces=(None,)))
        try:
            report, _review, _ops = adjudicate(context, gate, metadata)
            payload = json.loads(report.to_json())
            payload["candidates"][0]["table_name"] = "tampered"
            with pytest.raises(ReportReplayError):
                report_from_dict(payload)
        finally:
            connection.close()

    def test_historical_report_replays_after_grant_reversion(
        self, cross_schema_engine
    ):
        metadata = _team_a_metadata()
        registry = AuthorizationRegistry()
        registry.register_grant(_grant(version=1))
        registry.register_grant(
            _grant(version=2, namespaces=(None, "team_a"))
        )
        registry.freeze()
        context, connection = _context(cross_schema_engine, metadata)
        try:
            old_gate = ScopeGate(registry.get_grant("team-a", 1))
            old_report, _review, _ops = adjudicate(
                context, old_gate, metadata
            )
            payload = json.loads(old_report.to_json())

            # a later reader still resolves the v1 pin and replays verbatim
            rerun = replay_against_database(
                report_from_dict(payload), registry, context, metadata
            )
            assert rerun.report_checksum == old_report.report_checksum
        finally:
            connection.close()

    def test_structural_drift_breaks_replay(self, cross_schema_engine):
        metadata = _team_a_metadata()
        registry = _registry_with(_grant(version=1))
        context, connection = _context(cross_schema_engine, metadata)
        try:
            gate = ScopeGate(registry.get_grant("team-a", 1))
            old_report, _review, _ops = adjudicate(context, gate, metadata)

            # database structure changes underneath the stored report
            connection.execute(
                text("ALTER TABLE fact_sales ADD COLUMN later_col varchar(5)")
            )
            with pytest.raises(ReportReplayError):
                replay_against_database(
                    old_report, registry, context, metadata
                )
        finally:
            connection.close()


# ---------------------------------------------------------------------------
# reflection budget / efficiency
# ---------------------------------------------------------------------------


class ReflectionBudgetTest(TestBase):
    def test_autogenerate_adds_no_sql_round_trips(
        self, cross_schema_engine
    ):
        metadata = _team_a_metadata()
        context, connection = _context(cross_schema_engine, metadata)
        gate = ScopeGate(_grant(namespaces=(None,)))
        try:
            review = reflect_governed_scope(context, gate)
            statements = []

            @event.listens_for(connection, "before_cursor_execute")
            def _record(*args):
                statements.append(args[2])

            run_scoped_autogenerate(context, review, metadata)
            assert statements == []
        finally:
            connection.close()

    def test_scoped_review_under_one_quarter_of_full_review(self):
        engine = create_engine("sqlite://")
        namespaces = [None] + [f"ns{i}" for i in range(9)]
        with engine.begin() as conn:
            for index in range(9):
                conn.execute(
                    text(f"ATTACH DATABASE ':memory:' AS ns{index}")
                )
            for namespace in namespaces:
                prefix = f"{namespace}." if namespace else ""
                for table_index in range(50):
                    conn.execute(
                        text(
                            f"CREATE TABLE {prefix}fact_{table_index}("
                            "id integer primary key, amount integer)"
                        )
                    )

        metadata = MetaData()
        Table(
            "fact_0",
            metadata,
            Column("id", Integer, primary_key=True),
            Column("amount", Integer),
            Column("region", String(20)),
        )
        registry = _registry_with(_grant(namespaces=(None,)))
        context, connection = _context(engine, metadata)
        try:
            gate = ScopeGate(registry.get_grant("team-a", 1))
            report, _review, _ops = adjudicate(context, gate, metadata)
            reflection = report.reflection
            assert reflection["sql_ratio_vs_full_review"] < 0.25
            assert reflection["ratio_vs_full_review"] < 0.25
        finally:
            connection.close()
            engine.dispose()


# ---------------------------------------------------------------------------
# error hierarchy
# ---------------------------------------------------------------------------


class ErrorHierarchyTest(TestBase):
    def test_governance_errors_share_base(self):
        assert issubclass(UnknownGrantError, GovernanceError)
        assert issubclass(InvalidAuthorizationError, GovernanceError)
        assert issubclass(MixedScopeError, GovernanceError)
        assert issubclass(ReportReplayError, GovernanceError)
