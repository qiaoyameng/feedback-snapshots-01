from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from device_merge import core  # noqa: E402


def cli(*args: str) -> dict:
    proc = subprocess.run(
        [sys.executable, "-m", "device_merge", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"bad JSON (exit {proc.returncode}): {proc.stdout}\n{proc.stderr}") from exc
    payload["_exit"] = proc.returncode
    return payload


class DeviceMergeContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "merge.sqlite")
        result = cli("init", "--db", self.db, "--force")
        self.assertTrue(result["ok"], result)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def preflight(self) -> dict:
        return cli("preflight", "--db", self.db)

    def group(self, code: str) -> dict:
        return next(g for g in self.preflight()["groups"] if g["group_code"] == code)

    def test_initial_decision_matrix(self) -> None:
        result = self.preflight()
        self.assertEqual(result["summary"]["ready"], ["B"])
        self.assertEqual(
            self.group("A")["status"], "blocked_pending_decision"
        )
        self.assertEqual(
            self.group("A")["acceptance_conflicts"][0]["business_refs"],
            ["ACC-A-001", "ACC-A-OLD-002"],
        )
        self.assertEqual(self.group("B")["status"], "ready")
        self.assertEqual(self.group("B")["period_conflicts"], [])
        self.assertEqual(self.group("CP-NAME")["status"], "independent_no_merge")
        self.assertEqual(self.group("ONE-SIDED")["status"], "pending_manual_check")

    def test_a_without_retain_decision_is_refused_and_refs_untouched(self) -> None:
        result = cli(
            "request",
            "--db",
            self.db,
            "--group",
            "A",
            "--approval-ref",
            "APPROVAL-A-NO-DECISION",
            "--approved-by",
            "tester",
        )
        self.assertFalse(result["ok"])
        self.assertEqual(
            result["preflight"]["status"], "blocked_pending_decision"
        )
        live = cli("live", "--db", self.db, "--group", "A")
        refs = {r["business_ref"]: r["device_id"] for r in live["groups"][0]["references"]}
        self.assertEqual(refs["ACC-A-001"], 1)
        self.assertEqual(refs["ACC-A-OLD-002"], 2)

    def test_a_retain_decision_still_reports_both_candidates(self) -> None:
        blocked = self.group("A")
        ready = cli(
            "preflight",
            "--db",
            self.db,
            "--group",
            "A",
            "--retain-acceptance-ref",
            "ACC-A-001",
        )["groups"][0]
        self.assertEqual(ready["status"], "ready_with_retain")
        self.assertEqual(
            ready["acceptance_conflicts"][0]["business_refs"],
            blocked["acceptance_conflicts"][0]["business_refs"],
        )
        self.assertEqual(ready["retain_decision"]["retained_business_ref"], "ACC-A-001")
        self.assertEqual(
            ready["retain_decision"]["superseded_business_ref"], "ACC-A-OLD-002"
        )

    def test_b_merge_moves_every_live_reference(self) -> None:
        request = cli(
            "request",
            "--db",
            self.db,
            "--group",
            "B",
            "--approval-ref",
            "APPROVAL-B-TEST",
            "--approved-by",
            "tester",
            "--request-id",
            "REQ-B-TEST",
        )
        self.assertTrue(request["ok"], request)
        applied = cli("apply", "--db", self.db, "--request-id", "REQ-B-TEST")
        self.assertTrue(applied["ok"], applied)
        live = cli("live", "--db", self.db, "--group", "B")
        refs = live["groups"][0]["references"]
        self.assertEqual(len(refs), 7)
        self.assertTrue(all(ref["device_id"] == 3 for ref in refs), refs)
        devices = {d["id"]: d for d in live["groups"][0]["devices"]}
        self.assertEqual(devices[4]["status"], "merged")
        self.assertEqual(devices[4]["merged_into_id"], 3)
        self.assertTrue(cli("verify", "--db", self.db)["ok"])

    def test_history_replay_is_stable_across_merge(self) -> None:
        before = cli("history", "--db", self.db, "--as-of", "2026-12-01T00:00:00Z")
        cli(
            "request",
            "--db",
            self.db,
            "--group",
            "B",
            "--approval-ref",
            "APPROVAL-B-HISTORY",
            "--approved-by",
            "tester",
            "--request-id",
            "REQ-B-HISTORY",
        )
        cli("apply", "--db", self.db, "--request-id", "REQ-B-HISTORY")
        after = cli("history", "--db", self.db, "--as-of", "2026-12-01T00:00:00Z")
        self.assertEqual(before, after)
        old = cli(
            "history",
            "--db",
            self.db,
            "--as-of",
            "2026-12-01T00:00:00Z",
            "--group",
            "B",
        )["groups"][0]["references"]
        numbers = {
            f"{entry['ref_type']}:{entry['business_ref']}": entry["versions"][0]["device_no"]
            for entry in old
        }
        self.assertEqual(numbers["maintenance:WO-B-OLD-88"], "B-2001-old")
        self.assertEqual(numbers["inspection:INSP-B-OLD-99"], "B-2001-old")

    def test_request_survives_disconnect_and_retry_is_complete(self) -> None:
        request = cli(
            "request",
            "--db",
            self.db,
            "--group",
            "B",
            "--approval-ref",
            "APPROVAL-B-DISCONNECT",
            "--approved-by",
            "tester",
            "--request-id",
            "REQ-B-DISCONNECT",
        )
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "device_merge",
                "apply",
                "--db",
                self.db,
                "--request-id",
                "REQ-B-DISCONNECT",
                "--disconnect-before-commit",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        after_crash = cli("live", "--db", self.db, "--group", "B")
        refs = after_crash["groups"][0]["references"]
        self.assertTrue(
            any(ref["business_ref"] == "WO-B-OLD-88" and ref["device_id"] == 4 for ref in refs)
        )
        self.assertTrue(
            any(
                item["request_id"] == "REQ-B-DISCONNECT" and item["status"] == "accepted"
                for item in after_crash["requests"]
            )
        )
        old = cli(
            "history",
            "--db",
            self.db,
            "--as-of",
            "2026-12-01T00:00:00Z",
            "--group",
            "B",
        )
        self.assertTrue(old["ok"], old)
        retried = cli(
            "request",
            "--db",
            self.db,
            "--group",
            "B",
            "--approval-ref",
            "APPROVAL-B-DISCONNECT",
            "--approved-by",
            "tester",
            "--request-id",
            "REQ-B-DISCONNECT",
        )
        self.assertEqual(retried["created"], False)
        applied = cli("apply", "--db", self.db, "--request-id", "REQ-B-DISCONNECT")
        self.assertTrue(applied["ok"], applied)
        recovered = cli("live", "--db", self.db, "--group", "B")
        self.assertTrue(
            all(ref["device_id"] == 3 for ref in recovered["groups"][0]["references"])
        )
        new = cli(
            "history",
            "--db",
            self.db,
            "--as-of",
            core.DEFAULT_EFFECTIVE_AT,
            "--group",
            "B",
        )
        self.assertTrue(new["ok"], new)

    def test_a_retain_application_keeps_superseded_row(self) -> None:
        cli(
            "request",
            "--db",
            self.db,
            "--group",
            "A",
            "--approval-ref",
            "APPROVAL-A-RETAIN-TEST",
            "--approved-by",
            "tester",
            "--request-id",
            "REQ-A-TEST",
            "--retain-acceptance-ref",
            "ACC-A-OLD-002",
        )
        applied = cli("apply", "--db", self.db, "--request-id", "REQ-A-TEST")
        self.assertTrue(applied["ok"], applied)
        live = cli("live", "--db", self.db, "--group", "A")
        refs = {ref["business_ref"]: ref for ref in live["groups"][0]["references"]}
        self.assertEqual(refs["ACC-A-OLD-002"]["status"], "active")
        self.assertEqual(refs["ACC-A-OLD-002"]["device_id"], 1)
        self.assertEqual(refs["ACC-A-001"]["status"], "superseded")
        self.assertEqual(refs["ACC-A-001"]["superseded_by"], 2)
        self.assertTrue(cli("verify", "--db", self.db)["ok"])


if __name__ == "__main__":
    unittest.main()
