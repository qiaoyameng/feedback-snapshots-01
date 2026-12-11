"""班报出件场景的回归测试（unittest，可被 pytest 直接收集）。

运行：
    .venv/bin/python -m unittest discover -s tests -v
    python3 -m pytest tests -v
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from shiftreport import scenario_data as sd
from shiftreport.demo import run_demo
from shiftreport.domain import Event, Window, assign_window, recompute_station, utc_sorted
from shiftreport.scenario import (
    apply_ab_correction,
    apply_dst_correction,
    load_confirmed_view,
    signoff_c3_later_offset,
)
from shiftreport.seed import build_base_database
from shiftreport.storage import LEGACY_CSV_PATH, LEGACY_HEADER, connect_db
from shiftreport.verify import run_verification


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TimeAndClassificationTests(unittest.TestCase):
    def test_two_wall_0130_in_dst_fallback_are_distinct_utc_instants(self) -> None:
        self.assertEqual(sd.C1_EPOCH, 1793511000)  # 2026-11-01T05:30:00Z
        self.assertEqual(sd.C2_EPOCH, 1793514600)  # 2026-11-01T06:30:00Z
        self.assertEqual(sd.C2_EPOCH - sd.C1_EPOCH, 3600)
        ordered = utc_sorted([
            Event("C2", "C", "C2", 1, sd.C2_WALL, -300, sd.C2_EPOCH),
            Event("C3", "C", "C3", 1, sd.C3_WALL, None, None, status="PENDING"),
            Event("C1", "C", "C1", 1, sd.C1_WALL, -240, sd.C1_EPOCH),
        ])
        self.assertEqual([e.event_id for e in ordered[:2]], ["C1", "C2"])
        self.assertIsNone(ordered[-1].utc_epoch)

    def test_corrected_cutoff_sits_between_two_0130_utc(self) -> None:
        self.assertTrue(sd.C1_EPOCH < sd.C_EARLY_END_CR_EPOCH < sd.C2_EPOCH)
        self.assertEqual(sd.C_EARLY_END_CR_EPOCH, sd.C1_EPOCH + 15 * 60)  # 05:45Z

    def test_exact_boundary_belongs_to_later_shift(self) -> None:
        night = Window("N", "A", "night", "", 100, 200)
        day = Window("D", "A", "day", "", 200, 400)
        self.assertEqual(assign_window(200, [night, day]).window_id, "D")
        self.assertEqual(assign_window(199, [night, day]).window_id, "N")

    def test_station_isolation_and_same_instant_events_stay_separate(self) -> None:
        windows = [
            Window("WA-N", "A", "A-night", "", 0, 100),
            Window("WA-D", "A", "A-day", "", 100, 200),
            Window("WB", "B", "B-independent", "", 0, 100),
        ]
        events = [
            Event("A1", "A", "A1", 3, "t", 0, 50),
            Event("B1", "B", "B1", 5, "t", 0, 50),
            Event("A2", "A", "A2", 4, "t", 99, 150),
        ]
        a_lines = recompute_station("A", windows, events)
        b_lines = recompute_station("B", windows, events)
        self.assertEqual([(l.event_no, l.qty, l.window_id) for l in a_lines],
                         [("A1", 3, "WA-N"), ("A2", 4, "WA-D")])
        self.assertEqual([(l.event_no, l.qty) for l in b_lines], [("B1", 5)])
        # 同 UTC 时刻的 A1/B1 分属不同工位，绝不合并
        self.assertEqual(a_lines[0].utc_epoch, b_lines[0].utc_epoch)

    def test_legacy_four_column_fixture_is_exact(self) -> None:
        header = LEGACY_CSV_PATH.read_text(encoding="utf-8").splitlines()[0].split(",")
        self.assertEqual(header, LEGACY_HEADER)
        text = LEGACY_CSV_PATH.read_text(encoding="utf-8")
        for token in ("A", sd.A_NIGHT_SHIFT_NO, "A1", "3", "A2", "4",
                      "B", sd.B_SHIFT_NO, "B1", "5"):
            self.assertIn(token, text)


class EndToEndDemoTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.out_dir = self.tmp / "output"
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.out_dir / "shift_report.db"
        self.legacy_before = _sha(LEGACY_CSV_PATH)

    async def asyncTearDown(self) -> None:
        self._tmp.cleanup()

    async def test_full_demo_is_green_and_keeps_legacy_csv_untouched(self) -> None:
        payload = await run_demo(self.db_path, self.out_dir, verbose=False)
        self.assertTrue(payload["ok"], msg=json.dumps(
            [c for c in payload["checks"] if not c["ok"]], ensure_ascii=False, indent=2))
        self.assertEqual(payload["failed"], 0)
        live = payload["live_concurrency"]
        self.assertTrue(live["ok"], msg=json.dumps(live["checks"], ensure_ascii=False))
        self.assertEqual(_sha(LEGACY_CSV_PATH), self.legacy_before,
                         "流水线不得改写先前留下的四列 CSV")

        for relative in (
            "reports/20261208_旧日报_四列冻结.csv",
            "reports/20261208_新版日报_更正后.csv",
            "reports/20261101_旧日报_DST_四列冻结.csv",
            "reports/20261101_新版日报_DST_确认后.csv",
            "reports/事件追溯明细_报表到原事件.csv",
            "pending/待核清单_旧报时点.csv",
            "pending/待核清单_当前.csv",
            "audit_log.csv",
            "verification.json",
            "manifest.json",
            "shift_report.db",
        ):
            self.assertTrue((self.out_dir / relative).exists(), f"缺少出件 {relative}")

        # 冻结的 AB 四列 CSV 必须与既有原件逐字节一致
        frozen = (self.out_dir / "reports" / "20261208_旧日报_四列冻结.csv").read_bytes()
        self.assertEqual(frozen, LEGACY_CSV_PATH.read_bytes())

    async def test_manual_timeline_and_verification_battery(self) -> None:
        await build_base_database(self.db_path, reset=True)
        db = await connect_db(self.db_path)
        try:
            ab = await apply_ab_correction(db)
            await db.commit()
            crc = await apply_dst_correction(db)
            await db.commit()
            sig = await signoff_c3_later_offset(db)
            await db.commit()
        finally:
            await db.close()

        self.assertEqual(ab["four_columns"], [
            ("A", sd.A_NIGHT_SHIFT_NO, "A1", 3),
            ("A", sd.A_DAY_SHIFT_NO, "A2", 4),
        ])
        self.assertEqual(crc["four_columns"], [
            ("C", sd.C_EARLY_SHIFT_NO, "C1", 1),
            ("C", sd.C_LATE_SHIFT_NO, "C2", 1),
        ])
        self.assertEqual(sig["totals"][sd.C_LATE_SHIFT_NO], 2)
        self.assertEqual(sig["totals"][sd.C_EARLY_SHIFT_NO], 1)

        payload = await run_verification(self.db_path, None)
        self.assertTrue(payload["ok"], msg=json.dumps(
            [c for c in payload["checks"] if not c["ok"]], ensure_ascii=False, indent=2))

        view_a = await load_confirmed_view(self.db_path)
        view_b = await load_confirmed_view(self.db_path)
        self.assertEqual(json.dumps(view_a, ensure_ascii=False, sort_keys=True),
                         json.dumps(view_b, ensure_ascii=False, sort_keys=True))
        self.assertEqual(view_a["pending_open"], [])
        self.assertEqual(
            [(p["event_id"], p["status"]) for p in view_a["pending_history"]],
            [("C3", "RESOLVED")],
        )

    async def test_issued_report_triggers_block_mutation(self) -> None:
        await build_base_database(self.db_path, reset=True)
        db = await connect_db(self.db_path)
        try:
            with self.assertRaises(Exception):
                await db.execute("BEGIN")
                await db.execute(
                    "UPDATE report_lines SET qty = 999 WHERE report_id = ?",
                    (sd.AB_OLD_REPORT_ID,),
                )
                await db.commit()
            await db.rollback()

            with self.assertRaises(Exception):
                await db.execute("BEGIN")
                await db.execute(
                    "DELETE FROM report_versions WHERE report_id = ?",
                    (sd.DST_OLD_REPORT_ID,),
                )
                await db.commit()
            await db.rollback()
        finally:
            await db.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
