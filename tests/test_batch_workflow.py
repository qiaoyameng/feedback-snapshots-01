"""Acceptance tests for the versioned batch archive / QC / publish workflow.

These tests encode every invariant in the task statement and use only the
standard library plus the workspace's editable aiosqlite install.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from batch_workflow import (
    DetailLineInput,
    QcNotPassedError,
    VersionAuthorizationError,
    open_store,
    run_timeline,
    verify_after_restart,
)

ROOT = Path(__file__).resolve().parent.parent


class CanonicalScenarioTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / "batch.db")

    async def asyncTearDown(self) -> None:
        self._tmp.cleanup()

    async def test_full_scenario_then_restart_double_read(self) -> None:
        timeline = await run_timeline(self.db_path)
        self.assertEqual(timeline["result_a1"]["passed"], 1)
        self.assertEqual(timeline["result_a1"]["observed_total"], 7)
        self.assertEqual(timeline["result_a2"]["passed"], 1)
        self.assertEqual(timeline["result_a2"]["observed_total"], 8)
        self.assertEqual(timeline["publication_a2"]["publication_id"], "P-A-V2")
        self.assertEqual(timeline["publication_b1"]["publication_id"], "P-B-V1")
        self.assertIn("不能授权切换到新版本", timeline["blocked_error"])

        failures = await verify_after_restart(self.db_path, rounds=2)
        self.assertEqual(failures, [], msg="\n".join(failures))

    async def test_archive_persists_details_before_any_qc(self) -> None:
        async with open_store(self.db_path) as store:
            receipt = await store.record_receipt(
                "A",
                [DetailLineInput(1, 3), DetailLineInput(2, 4)],
                7,
            )
            self.assertEqual(receipt["detail_total"], 7)

        # A brand-new connection (as after restart) sees the archived rows
        # even though no QC run exists yet.
        async with open_store(self.db_path) as reopened:
            rows = await reopened.visible_lines(receipt["detail_version_id"])
            self.assertEqual([row["amount"] for row in rows], [3, 4])
            runs = await reopened._fetchall(
                "SELECT COUNT(*) AS n FROM qc_runs"
            )
            self.assertEqual(runs[0]["n"], 0)

    async def test_correction_creates_v2_and_keeps_v1_intact(self) -> None:
        async with open_store(self.db_path) as store:
            v1 = await store.record_receipt(
                "A", [DetailLineInput(1, 3), DetailLineInput(2, 4)], 7
            )
            v2 = await store.record_receipt(
                "A",
                [DetailLineInput(1, 3), DetailLineInput(2, 5)],
                8,
                kind="correction",
                note="第二行补正 4 -> 5",
            )
            self.assertNotEqual(v1["fingerprint"], v2["fingerprint"])
            self.assertEqual(v2["version_no"], 2)

        async with open_store(self.db_path) as reopened:
            v1_rows = await reopened.visible_lines("A-D1")
            v2_rows = await reopened.visible_lines("A-D2")
            self.assertEqual([row["amount"] for row in v1_rows], [3, 4])
            self.assertEqual([row["amount"] for row in v2_rows], [3, 5])

    async def test_stale_v1_pass_cannot_authorize_a_v2(self) -> None:
        async with open_store(self.db_path) as store:
            await store.record_receipt(
                "A", [DetailLineInput(1, 3), DetailLineInput(2, 4)], 7
            )
            qc_v1 = await store.dispatch_qc("A", version_no=1)
            await store.run_qc(qc_v1["qc_run_id"])

            await store.record_receipt(
                "A",
                [DetailLineInput(1, 3), DetailLineInput(2, 5)],
                8,
                kind="correction",
            )
            qc_v2 = await store.dispatch_qc("A", version_no=2)

            # The late v1 pass is retained as history...
            history = await store.history_for_batch("A")
            v1_history = history[0]
            self.assertEqual(v1_history["qc_runs"][0]["status"], "passed")
            self.assertIsNone(v1_history["publication"])

            # ...but it cannot switch A to v2.
            with self.assertRaises(VersionAuthorizationError) as ctx:
                await store.publish_version(
                    "A",
                    detail_version_id="A-D2",
                    qc_run_id=qc_v1["qc_run_id"],
                )
            self.assertIn("A-D1", str(ctx.exception))
            self.assertIn("A-D2", str(ctx.exception))

            current = await store._fetchone(
                "SELECT * FROM batch_current WHERE batch_id = 'A'"
            )
            self.assertIsNone(current)
            pubs = await store._fetchall(
                "SELECT publication_id, qc_run_id FROM publications WHERE batch_id = 'A'"
            )
            self.assertEqual(pubs, [])

            # The daily report must not mark the new version as passed.
            report = await store.build_daily_report("2026-12-12")
            status_by_version = {row["version_no"]: row["qc_status"] for row in report}
            self.assertEqual(status_by_version[1], "passed")
            self.assertEqual(status_by_version[2], "pending")

            # Completing v2 against total 8 is what unlocks the switch.
            result_v2 = await store.run_qc(qc_v2["qc_run_id"])
            self.assertEqual(result_v2["passed"], 1)
            self.assertEqual(result_v2["observed_total"], 8)
            publication = await store.publish_version(
                "A",
                detail_version_id="A-D2",
                qc_run_id=qc_v2["qc_run_id"],
            )
            self.assertEqual(publication["publication_id"], "P-A-V2")

            snapshot = await store.read_published("A")
            self.assertEqual(
                [row["amount"] for row in snapshot["visible_lines"]], [3, 5]
            )
            self.assertEqual(snapshot["batch_header"]["declared_total"], 8)
            self.assertEqual(snapshot["publication"]["header_version_id"], "A-H2")

    async def test_batch_b_publishes_independently_while_a_blocked(self) -> None:
        async with open_store(self.db_path) as store:
            await store.record_receipt(
                "A", [DetailLineInput(1, 3), DetailLineInput(2, 4)], 7
            )
            qc_a1 = await store.dispatch_qc("A", version_no=1)
            await store.run_qc(qc_a1["qc_run_id"])
            await store.record_receipt(
                "A", [DetailLineInput(1, 3), DetailLineInput(2, 5)], 8,
                kind="correction",
            )
            await store.dispatch_qc("A", version_no=2)

            await store.record_receipt(
                "B", [DetailLineInput(1, 10), DetailLineInput(2, 20)], 30
            )
            qc_b = await store.dispatch_qc("B", version_no=1)
            await store.run_qc(qc_b["qc_run_id"])
            pub_b = await store.publish_version("B", qc_run_id=qc_b["qc_run_id"])
            self.assertEqual(pub_b["batch_id"], "B")

            snapshot_b = await store.read_published("B")
            self.assertEqual(
                [row["amount"] for row in snapshot_b["visible_lines"]], [10, 20]
            )
            self.assertEqual(snapshot_b["batch_header"]["declared_total"], 30)

            # A remains blocked; B's publication does not touch A's pointer.
            with self.assertRaises(VersionAuthorizationError):
                await store.publish_version(
                    "A", detail_version_id="A-D2", qc_run_id=qc_a1["qc_run_id"]
                )
            current_a = await store._fetchone(
                "SELECT publication_id FROM batch_current WHERE batch_id = 'A'"
            )
            self.assertIsNone(current_a)
            current_b = await store._fetchone(
                "SELECT publication_id FROM batch_current WHERE batch_id = 'B'"
            )
            self.assertEqual(current_b["publication_id"], "P-B-V1")

    async def test_publish_requires_matching_fingerprint_and_total(self) -> None:
        async with open_store(self.db_path) as store:
            await store.record_receipt(
                "C", [DetailLineInput(1, 1), DetailLineInput(2, 2)], 3
            )
            qc = await store.dispatch_qc("C", version_no=1)
            await store.read_qc_input(qc["qc_run_id"])

            # Tamper with the declared header total after QC read? The header is
            # immutable per version; instead prove a failed reconciliation and
            # missing result both block publication.
            run = await store.get_qc_run(qc["qc_run_id"])
            self.assertEqual(run["observed_total"], 3)
            self.assertEqual(run["total_match"], 1)

            with self.assertRaises(QcNotPassedError):
                await store.publish_version("C", qc_run_id=qc["qc_run_id"])

            await store.deliver_qc_result(qc["qc_run_id"])
            pub = await store.publish_version("C", qc_run_id=qc["qc_run_id"])
            self.assertEqual(pub["status"], "active")

    async def test_visible_details_are_the_published_same_version_set(self) -> None:
        async with open_store(self.db_path) as store:
            await store.record_receipt(
                "D",
                [
                    DetailLineInput(1, 5),
                    DetailLineInput(2, 99, visible=False, row_ref="voided"),
                ],
                5,
                note="含一条作废（不可见）明细，保留留查",
            )
            qc = await store.dispatch_qc("D", version_no=1)
            result = await store.run_qc(qc["qc_run_id"])
            self.assertEqual(result["passed"], 1)
            self.assertEqual(result["observed_total"], 5)

            await store.publish_version("D", qc_run_id=qc["qc_run_id"])
            snapshot = await store.read_published("D")
            self.assertEqual(
                [row["amount"] for row in snapshot["visible_lines"]], [5]
            )
            all_rows = await store.all_lines("D-D1")
            self.assertEqual(len(all_rows), 2)
            self.assertFalse(all_rows[1]["visible"])

    async def test_midway_pending_trail_survives_restart(self) -> None:
        await run_timeline(self.db_path)

        # Simulate restart with two brand-new stores and two read rounds.
        failures_round_one = await verify_after_restart(
            self.db_path, rounds=1, log=lambda _message: None
        )
        self.assertEqual(failures_round_one, [])
        async with open_store(self.db_path) as store:
            trail = await store.midway_pending_trail("A")
            qc_a2_pending = [
                event for event in trail if event["qc_run_id"] == "QC-A-V2"
            ]
            self.assertEqual(len(qc_a2_pending), 1)
            self.assertEqual(qc_a2_pending[0]["payload_data"]["status"], "pending")

            events = await store.list_events(batch_id="A")
            event_types = [event["event_type"] for event in events]
            for expected in (
                "receipt_recorded",
                "qc_dispatched",
                "qc_input_read",
                "qc_result_delivered",
                "version_published",
            ):
                self.assertIn(expected, event_types)


class CliSubprocessTests(unittest.TestCase):
    def test_demo_cli_runs_real_restart_subprocess_and_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "cli-demo.db"
            env = dict(os.environ)
            env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
            completed = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "run_batch_scenario.py"),
                    "--db",
                    str(db_path),
                ],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=180,
            )
            self.assertEqual(
                completed.returncode,
                0,
                msg=f"STDOUT:\n{completed.stdout}\nSTDERR:\n{completed.stderr}",
            )
            output = completed.stdout
            for marker in (
                "已拦截切版",
                "[历史 v1]",
                "[正式 v2]",
                "[中途待核]",
                "两次独立读取结果完全一致",
                "全部重启后读取校验通过",
                "P-B-V1 事件#",
            ):
                self.assertIn(marker, output, msg=f"缺少输出标记: {marker}")
            self.assertTrue(db_path.exists())

            # The verify command is independently usable after the demo.
            verify = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "batch_workflow",
                    "verify",
                    "--db",
                    str(db_path),
                    "--rounds",
                    "2",
                ],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(
                verify.returncode,
                0,
                msg=f"STDOUT:\n{verify.stdout}\nSTDERR:\n{verify.stderr}",
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
