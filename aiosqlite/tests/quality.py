# Copyright Amethyst Reese
# Licensed under the MIT license

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

import aiosqlite
from aiosqlite.quality import (
    QualityDesk,
    RuleVersion,
    seed_reference_scenario,
)


class QualityDeskTest(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        td = TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.db_path = Path(td.name).resolve() / "quality.db"

    async def open_desk(self, *, install: bool = True) -> QualityDesk:
        db = await aiosqlite.connect(self.db_path)
        self.addAsyncCleanup(db.close)
        desk = QualityDesk(db)
        if install:
            await desk.install()
            await seed_reference_scenario(desk)
            await desk.publish("2025-Q4")
            await desk.publish("2026-Q1")
        return desk

    async def test_reference_publications(self) -> None:
        """Old quarter reports A=6; new quarter reports A=6 and B=3."""
        desk = await self.open_desk()

        old = await desk.report("2025-Q4")
        self.assertEqual([(row.source, row.measure) for row in old], [("A", 6)])

        new = await desk.report("2026-Q1")
        self.assertEqual(
            [(row.source, row.measure, row.applied_rule) for row in new],
            [("A", 6, "v1"), ("B", 3, "v2"), ("C", None, None)],
        )
        statuses = {row.source: row.status for row in new}
        self.assertEqual(statuses, {"A": "confirmed", "B": "confirmed", "C": "pending"})

    async def test_new_report_filter_returns_only_b(self) -> None:
        """Filtering the new report at < 4 must not leak A or unresolved C."""
        desk = await self.open_desk()
        rows = await desk.report("2026-Q1", max_measure=4)
        self.assertEqual([row.source for row in rows], ["B"])
        self.assertEqual(await desk.report("2025-Q4", max_measure=4), [])

    async def test_old_entry_point_has_no_new_row(self) -> None:
        """The legacy SQL shape also filters C out of the new quarter."""
        desk = await self.open_desk()
        legacy_new = await desk.legacy_report("2026-Q1", max_measure=4)
        legacy_old = await desk.legacy_report("2025-Q4", max_measure=4)
        self.assertEqual([row.source for row in legacy_new], ["B"])
        self.assertEqual(legacy_old, [])

    async def test_publication_is_durable_after_reconnect(self) -> None:
        """Historical and current reports survive closing the connection."""
        desk = await self.open_desk()
        before = {
            publication: [
                (row.source, row.measure, row.applied_rule, row.status)
                for row in await desk.report(publication)
            ]
            for publication in ("2025-Q4", "2026-Q1")
        }
        await desk.db.close()

        reopened = await self.open_desk(install=False)
        after = {
            publication: [
                (row.source, row.measure, row.applied_rule, row.status)
                for row in await reopened.report(publication)
            ]
            for publication in ("2025-Q4", "2026-Q1")
        }
        self.assertEqual(before, after)

    async def test_snapshot_pins_old_query_across_release(self) -> None:
        """An old query opened before a rule release keeps the old result."""
        desk = await self.open_desk()

        async with desk.snapshot("2026-Q1") as snapshot:
            before = await snapshot.report(max_measure=4)
            self.assertEqual([row.source for row in before], ["B"])

            await desk.bind_legacy("v2")
            await desk.add_declarations(
                "2026-Q1", [("A", "v2", "late-issuer", "late declaration")]
            )

            during = await snapshot.report(max_measure=4)
            self.assertEqual([row.source for row in during], ["B"])

        current = await desk.report("2026-Q1", max_measure=4)
        self.assertEqual([row.source for row in current], ["B"])

    async def test_conflicting_declarations_are_withheld(self) -> None:
        """Two effective versions for one source withhold only that source."""
        desk = await self.open_desk()
        await desk.add_declarations(
            "2026-Q1", [("A", "v2", "other-issuer", "conflicting declaration")]
        )
        await desk.publish("2026-Q1", replace=True)

        rows = {row.source: row for row in await desk.report("2026-Q1")}
        self.assertEqual(rows["A"].status, "conflict")
        self.assertIsNone(rows["A"].measure)
        self.assertEqual((rows["B"].status, rows["B"].measure), ("confirmed", 3))
        self.assertEqual(rows["C"].status, "pending")

        filtered = await desk.report("2026-Q1", max_measure=4)
        self.assertEqual([row.source for row in filtered], ["B"])

    async def test_rule_provenance_is_recorded(self) -> None:
        """Each publication records the SQL and real rule calls behind it."""
        desk = await self.open_desk()
        audit = await desk.audit("2026-Q1")
        self.assertIsNotNone(audit)
        assert audit is not None
        self.assertEqual(audit["rule_versions"], ["v1", "v2"])
        self.assertTrue(audit["report_sql"])

        calls = await desk.rule_calls("2026-Q1", phase="publish")
        versions = {call.version for call in calls}
        self.assertEqual(versions, {"v1", "v2"})
        self.assertTrue(
            all(
                call.function_name.startswith("quality_measure_")
                for call in calls
            )
        )

        artifact = await desk.artifact("2026-Q1")
        self.assertEqual(artifact["rule_usage"], {"v1": 1, "v2": 1})

    async def test_published_report_is_immutable(self) -> None:
        desk = await self.open_desk()
        with self.assertRaisesRegex(ValueError, "immutable"):
            await desk.publish("2026-Q1")

    async def test_diagnosis_detects_connection_rule(self) -> None:
        """A connection bound to the old alias is identified as such."""
        desk = await self.open_desk()
        diagnosis = await desk.diagnose("2026-Q1")
        self.assertEqual(diagnosis.cause, "connection_rule")
        self.assertFalse(diagnosis.safe_to_report)

    async def test_diagnosis_detects_stale_index(self) -> None:
        """An old expression index is distinguished from an old connection."""
        desk = await self.open_desk()
        await desk.bind_legacy("v2")
        diagnosis = await desk.diagnose("2026-Q1")
        self.assertEqual(diagnosis.cause, "stale_index")
        self.assertFalse(diagnosis.safe_to_report)
        self.assertEqual(diagnosis.scanned, (("A", 3), ("B", 3)))
        self.assertTrue(
            any(
                "legacy_quality_measure_idx" in line
                for line in diagnosis.query_plans["indexed"]
            )
        )

    async def test_diagnosis_is_ok_after_index_rebuild(self) -> None:
        """After the index is rebuilt for the bound alias, paths agree."""
        desk = await self.open_desk()
        await desk.bind_legacy("v2")
        await desk.rebuild_indexes()
        diagnosis = await desk.diagnose("2026-Q1")
        self.assertEqual(diagnosis.cause, "entrypoint_rule")
        # The version-aware entry points are safe even while the compatibility
        # alias is bound to another release.
        versioned = await desk.versioned_report("2026-Q1")
        self.assertEqual(
            [(row.source, row.measure) for row in versioned], [("A", 6), ("B", 3)]
        )
        self.assertFalse(diagnosis.connection_rule_is_old)

        history = await desk.diagnosis_history("2026-Q1")
        self.assertEqual([item["cause"] for item in history], ["entrypoint_rule"])
        self.assertTrue(history[0]["details"]["probe_calls"])

    async def test_diagnosis_reports_both_old_rule_and_index(self) -> None:
        """A stale connection and a stale index are reported separately."""
        desk = await self.open_desk()
        # Build the legacy index while the alias is still v1, then move the
        # connection to v2 without rebuilding: the index now has old entries.
        await desk.rebuild_indexes()
        await desk.bind_legacy("v2")
        diagnosis = await desk.diagnose("2026-Q1")
        self.assertEqual(diagnosis.cause, "stale_index")
        self.assertFalse(diagnosis.safe_to_report)
        self.assertTrue(diagnosis.index_is_stale)

        # Rebuild the legacy index for v2; both paths and probes now agree.
        await desk.rebuild_indexes()
        diagnosis = await desk.diagnose("2026-Q1")
        self.assertEqual(diagnosis.cause, "entrypoint_rule")
        self.assertFalse(diagnosis.index_is_stale)

    async def test_entry_points_record_actual_rule_calls(self) -> None:
        """Each live entry point leaves a real, attributable rule call."""
        desk = await self.open_desk()
        await desk.versioned_report("2026-Q1", max_measure=4)
        evidence = await desk.entrypoint_evidence("2026-Q1", entrypoint="versioned")
        self.assertEqual(len(evidence), 1)
        self.assertTrue(evidence[0]["query_plan"])
        self.assertTrue(evidence[0]["probes"]["calls"])
        self.assertEqual(
            {call["version"] for call in evidence[0]["probes"]["calls"]},
            {"v1", "v2"},
        )

        await desk.legacy_report("2026-Q1", max_measure=4)
        evidence = await desk.entrypoint_evidence(
            "2026-Q1", entrypoint="legacy_indexed"
        )
        self.assertEqual(len(evidence), 1)
        self.assertTrue(evidence[0]["probes"]["calls"])
        self.assertEqual(
            evidence[0]["result"],
            [
                {
                    "applied_rule": "v2",
                    "measure": 3,
                    "source": "B",
                    "status": "confirmed",
                }
            ],
        )

    async def test_diagnosis_records_scanned_variants(self) -> None:
        """The diagnosis persists the indexed, scanned and probe evidence."""
        desk = await self.open_desk()
        await desk.diagnose("2026-Q1")
        calls = await desk.rule_calls("2026-Q1")
        phases = {call.phase for call in calls}
        self.assertIn("diagnose_probe", phases)
        self.assertIn("diagnose_versioned_probe", phases)

        history = await desk.diagnosis_history("2026-Q1")
        details = history[0]["details"]
        self.assertIn("query_plans", details)
        self.assertIn("integrity_check", details)
        self.assertEqual(details["indexed_probe"], [6, 6, 6])
        self.assertEqual(details["scanned_probe"], [6, 6, 6])
        self.assertTrue(details["scanned_probe_calls"])
        self.assertTrue(details["probe_calls"])

    async def test_unversioned_alias_never_changes_versioned_rows(self) -> None:
        """Binding the legacy name to v2 does not rewrite declared v1 rows."""
        desk = await self.open_desk()
        await desk.bind_legacy("v2")
        await desk.rebuild_indexes()

        versioned = await desk.versioned_report("2026-Q1")
        self.assertEqual(
            [(row.source, row.measure) for row in versioned], [("A", 6), ("B", 3)]
        )
        legacy = await desk.legacy_report("2026-Q1")
        self.assertEqual(
            [(row.source, row.measure) for row in legacy], [("A", 6), ("B", 3)]
        )

    async def test_atomic_generation_swap(self) -> None:
        """Declarations, alias and legacy index change in one transaction."""
        desk = await self.open_desk()
        await desk.replace_declarations_atomically(
            "2026-Q1",
            [
                ("A", "v2", "issuer", "adopted half-unit definition"),
                ("B", "v2", "issuer", "issuer declares half-unit measurement"),
            ],
            new_legacy_version="v2",
        )
        await desk.publish("2026-Q1", replace=True)

        rows = await desk.report("2026-Q1")
        self.assertEqual(
            [(row.source, row.measure, row.applied_rule) for row in rows],
            [("A", 3, "v2"), ("B", 3, "v2"), ("C", None, None)],
        )
        diagnosis = await desk.diagnose("2026-Q1")
        self.assertEqual(diagnosis.cause, "ok")
        self.assertTrue(diagnosis.safe_to_report)
        self.assertFalse(diagnosis.index_is_stale)
        self.assertFalse(diagnosis.connection_rule_is_old)

    async def test_legacy_binding_survives_reconnect(self) -> None:
        """A reopened connection restores the persisted alias binding."""
        desk = await self.open_desk()
        await desk.bind_legacy("v2")
        await desk.rebuild_indexes()
        await desk.db.close()

        reopened = await self.open_desk(install=False)
        await reopened.install()
        self.assertEqual(reopened.legacy_version, "v2")
        alias_probe = await reopened._scalar("SELECT quality_measure(?)", (6,))
        self.assertEqual(alias_probe, 3)

        diagnosis = await reopened.diagnose("2026-Q1")
        self.assertEqual(diagnosis.cause, "entrypoint_rule")
        self.assertFalse(diagnosis.index_is_stale)
        self.assertFalse(diagnosis.connection_rule_is_old)
        versioned = await reopened.versioned_report("2026-Q1")
        self.assertEqual(
            [(row.source, row.measure) for row in versioned], [("A", 6), ("B", 3)]
        )

    async def test_cross_connection_snapshot_keeps_old_query(self) -> None:
        """A release on another connection cannot change an open export."""
        desk = await self.open_desk()
        other = await self.open_desk(install=False)
        await other.install()

        async with desk.snapshot("2025-Q4") as snapshot:
            before = await snapshot.report(max_measure=4)
            self.assertEqual([row.source for row in before], [])
            await other.add_rows("2025-Q4", [("late", "Z", 2, "late")])
            await other.add_declarations(
                "2025-Q4", [("Z", "v2", "late", "late rule")]
            )
            await other.publish("2025-Q4", replace=True)
            during = await snapshot.report(max_measure=4)
            self.assertEqual(during, before)

        after = await desk.report("2025-Q4", max_measure=4)
        self.assertEqual([row.source for row in after], ["Z"])

    async def test_rule_version_is_immutable(self) -> None:
        """A version cannot be silently redefined in the same rule book."""
        desk = await self.open_desk()
        with self.assertRaises(ValueError):
            desk.rules.add(RuleVersion("v1", 1, 3, False, "redefined"))

    async def test_unknown_publication_fails_loudly(self) -> None:
        desk = await self.open_desk()
        with self.assertRaises(KeyError):
            await desk.publish("2099-Q9")
        with self.assertRaises(KeyError):
            await desk.add_declarations("2026-Q1", [("A", "v9", "x", "y")])

    async def test_transition_never_reports_missing_source(self) -> None:
        """Neither entry point may treat unresolved C as a legal value."""
        desk = await self.open_desk()
        await desk.bind_legacy("v2")  # leave the legacy index one generation behind

        versioned = await desk.versioned_report("2026-Q1", max_measure=4)
        legacy_indexed = await desk.legacy_report("2026-Q1", max_measure=4)
        legacy_scanned = await desk.legacy_report(
            "2026-Q1", max_measure=4, force_scan=True
        )
        for rows in (versioned, legacy_indexed, legacy_scanned):
            self.assertNotIn("C", [row.source for row in rows])

    async def test_unknown_rule_is_rejected(self) -> None:
        desk = await self.open_desk()
        with self.assertRaises(KeyError):
            desk.rules.get("v9")
        with self.assertRaises(ValueError):
            RuleVersion("bad-version")
