"""Tests for the shift/daily incident reporting application."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from incident_report.model import (
    Correction,
    DeviceRecord,
    DeviceState,
    IncidentSubmission,
    PhysicalEvent,
    WorkShift,
    build_coverage,
    build_report,
    build_zone_sync,
    hourly_rate,
    local_date,
    local_dates,
)
from incident_report.recalc import recalculate
from incident_report.scenario import (
    boundary_reports,
    corrected_report,
    initial_report,
    appended_report,
    report_date_summary,
    scenario_records,
    scenario_events,
    scenario_submissions,
    sync_rows,
)
from incident_report.verify import (
    chart_pairs,
    external_links_preserved,
    formula_cells,
    named_ranges,
    read_workbook,
    sheet_map,
)
from incident_report.workbook import write_report_workbook


class TestCoverage(unittest.TestCase):
    """The device records, not the clock pair, define effective hours."""

    def test_night_shift_is_one_shift_with_stop_excluded(self):
        shift, records = scenario_records()
        coverage = build_coverage(shift, records)
        self.assertTrue(coverage.complete)
        self.assertEqual(coverage.hours, 3.0)
        self.assertEqual(coverage.stop_hours, 1.0)
        self.assertTrue(shift.crosses_local_midnight)
        shanghai = ZoneInfo("Asia/Shanghai")
        self.assertTrue(coverage.covers(datetime(2026, 12, 8, 22, 30, tzinfo=shanghai)))
        self.assertTrue(coverage.covers(datetime(2026, 12, 9, 0, 40, tzinfo=shanghai)))
        mid = datetime(2026, 12, 9, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
        self.assertFalse(coverage.covers(mid))
        self.assertTrue(coverage.stopped_at(mid))

    def test_incomplete_records_produce_zero_effective_hours(self):
        shift, _ = scenario_records()
        coverage = build_coverage(shift, ())
        self.assertFalse(coverage.complete)
        self.assertEqual(coverage.hours, 0.0)
        self.assertIn("no-observed-work", coverage.warnings)

    def test_handover_stop_at_shift_end_is_complete(self):
        zone = "Asia/Shanghai"
        day = date(2026, 12, 9)
        shift = WorkShift(
            shift_id=f"{day}-N",
            zone=zone,
            start=datetime.combine(day, time(22), tzinfo=ZoneInfo(zone)),
            end=datetime.combine(day + timedelta(days=1), time(2), tzinfo=ZoneInfo(zone)),
        )
        records = (
            DeviceRecord(
                "A",
                shift.start,
                DeviceState.RUNNING,
                "签到",
                "原件 A",
            ),
            DeviceRecord("B", shift.end, DeviceState.STOPPED, "交接停采", "原件 B"),
        )
        coverage = build_coverage(shift, records)
        self.assertTrue(coverage.complete)
        self.assertEqual(coverage.hours, 4.0)
        self.assertEqual(coverage.stop_hours, 0.0)


class TestBusinessDates(unittest.TestCase):
    """The same physical shift yields 1.5/1.5 hours on two local dates."""

    def test_midnight_split(self):
        shift, _ = scenario_records()
        self.assertEqual(
            local_dates(shift.start, shift.end, shift.zone),
            [date(2026, 12, 8), date(2026, 12, 9)],
        )

    def test_day_totals(self):
        summary = report_date_summary(initial_report())
        self.assertEqual(summary["hours"], 3.0)
        self.assertEqual(summary["confirmed"], 2)
        self.assertEqual(
            [(row["hours"], row["events"]) for row in summary["days"]],
            [(1.5, 1), (1.5, 1)],
        )

    def test_one_shift_row_for_cross_midnight_shift(self):
        detail = initial_report()
        self.assertEqual(len(detail.shift_lines), 1)
        self.assertEqual(len(detail.shift_lines[0].slices), 2)
        self.assertEqual(detail.shift_lines[0].hours, 3.0)


class TestEvents(unittest.TestCase):
    """Physical event ids, true times and duplicate paperwork."""

    def test_two_physical_events_and_one_pending_oral(self):
        report = initial_report()
        self.assertEqual(report.total_confirmed(), 2)
        self.assertEqual(len(report.pending_events), 1)
        self.assertEqual(report.pending_events[0].event.event_id, "EV-1209-002")

    def test_duplicate_copies_do_not_add_events(self):
        event_ids = [line.event.event_id for line in initial_report().event_lines]
        self.assertEqual(event_ids.count("EV-1208-001"), 1)
        self.assertEqual(event_ids.count("EV-1209-003"), 1)

    def test_duplicate_copy_time_does_not_move_the_shift(self):
        report = initial_report()
        line = next(
            row for row in report.event_lines if row.event.event_id == "EV-1208-001"
        )
        self.assertEqual(
            line.event.occurred_at,
            datetime(2026, 12, 8, 22, 30, tzinfo=ZoneInfo("Asia/Shanghai")),
        )
        self.assertEqual(line.business_date, date(2026, 12, 8))

    def test_event_rate(self):
        self.assertIsNone(hourly_rate(0, 0))
        self.assertEqual(hourly_rate(1, 1.5), 1 / 1.5)
        self.assertEqual(hourly_rate(0, 4.0), 0.0)


class TestCorrection(unittest.TestCase):
    """A correction to a duplicate copy leaves hours and counts unchanged."""

    def test_correction_changes_only_the_named_copy(self):
        initial = initial_report()
        corrected = corrected_report()
        self.assertEqual(initial.total_hours(), corrected.total_hours())
        self.assertEqual(initial.total_confirmed(), corrected.total_confirmed())
        line = next(
            row
            for row in corrected.event_lines
            if row.event.event_id == "EV-1208-001"
        )
        self.assertTrue(line.duplicate_confirmed)
        self.assertIn("COR-1210-001", line.correction_note)
        self.assertFalse(
            next(
                row
                for row in corrected.event_lines
                if row.event.event_id == "EV-1209-003"
            ).duplicate_confirmed
        )

    def test_correction_appears_on_shift_and_day(self):
        report = corrected_report()
        self.assertIn(
            "COR-1210-001",
            "".join(
                _correction_text
                for _correction_text in [
                    line.correction_note
                    for line in report.copy_corrected_events
                ]
            ),
        )


class TestSync(unittest.TestCase):
    """One actual interval projected onto two local calendars."""

    def test_local_dates_differ_but_merge_once(self):
        rows, merged = sync_rows()
        shanghai = [row for row in rows if row.zone == "Asia/Shanghai"]
        kolkata = [row for row in rows if row.zone == "Asia/Kolkata"]
        self.assertEqual(
            [row.local_date for row in shanghai],
            [date(2026, 12, 8), date(2026, 12, 9)],
        )
        self.assertEqual([row.local_date for row in kolkata], [date(2026, 12, 8)])
        self.assertEqual(merged.event_count, 2)
        self.assertEqual(merged.hours, 3.0)
        self.assertEqual(merged.source_book_event_count, 4)
        self.assertEqual(merged.duplicates_removed, 2)

    def test_each_local_book_finds_its_own_day(self):
        rows, _ = sync_rows()
        kolkata = next(row for row in rows if row.zone == "Asia/Kolkata")
        self.assertEqual(kolkata.local_date, date(2026, 12, 8))
        self.assertEqual(kolkata.hours, 3.0)


class TestWorkbook(unittest.TestCase):
    """Open both deliverables and verify saved values and chart caches."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.paths = {}
        for key, report in [
            ("initial", initial_report()),
            ("corrected", corrected_report()),
            ("appended", appended_report()),
            *boundary_reports().items(),
        ]:
            cls.paths[key] = os.path.join(cls.tmp.name, f"{key}.xlsx")
            write_report_workbook(report, cls.paths[key])

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_all_sheets_and_links_are_present(self):
        archive, sheets, mapping = read_workbook(self.paths["initial"])
        expected = {
            "导读",
            "日报",
            "班表",
            "班次明细",
            "覆盖明细",
            "事件台账",
            "原件",
            "设备记录",
            "更正",
            "同步报表",
            "同步证据",
            "同步事件",
            "同步合并事件",
            "复算",
        }
        self.assertEqual(set(sheets), expected)
        self.assertTrue(external_links_preserved(self.paths["initial"]))

    def test_saved_values_match_independent_recalculation(self):
        recalculated = recalculate(self.paths["initial"])
        _archive, sheets, _ = read_workbook(self.paths["initial"])
        for sheet_name, cells in recalculated.items():
            for ref, value in cells.items():
                cell = sheets[sheet_name].cells[ref]
                if value == "UNKNOWN":
                    self.fail(f"{sheet_name}!{ref} could not be recalculated")
                if isinstance(value, str):
                    self.assertEqual(value, cell.value)
                else:
                    self.assertAlmostEqual(float(cell.value), value, places=6)

    def test_daily_chart_points_match_saved_rates(self):
        series = chart_pairs(self.paths["initial"])["日报"][0]
        self.assertEqual(len(series.points), 2)
        for value in series.points.values():
            self.assertAlmostEqual(value, 2 / 3, places=6)

    def test_no_observation_chart_is_empty_not_zero(self):
        series = chart_pairs(self.paths["no_observation"])["日报"][0]
        self.assertEqual(series.points, {})
        self.assertEqual(series.pt_count, 2)

    def test_zero_incidents_chart_point_is_exact_zero(self):
        series = chart_pairs(self.paths["zero_incidents"])["日报"][0]
        self.assertEqual(series.points, {0: 0.0, 1: 0.0})

    def test_named_references_and_original_evidence(self):
        names = named_ranges(self.paths["initial"])
        self.assertIn("总_有效工时", names)
        self.assertIn("日_事件规则", names)
        _archive, sheets, _ = read_workbook(self.paths["initial"])
        device_ids = [
            sheets["设备记录"].cells[f"A{row}"].value
            for row in range(5, 8)
            if sheets["设备记录"].cells.get(f"A{row}")
        ]
        self.assertEqual(
            device_ids,
            ["DEV-1208-001", "DEV-1208-002", "DEV-1209-003"],
        )
        self.assertIn("签到", sheets["设备记录"].cells["E5"].value)
        event_ids = [
            sheets["事件台账"].cells[f"A{row}"].value
            for row in range(5, 8)
        ]
        self.assertEqual(
            event_ids,
            ["EV-1208-001", "EV-1209-002", "EV-1209-003"],
        )

    def test_corrected_workbook_keeps_hours_and_updates_status(self):
        _archive, sheets, _ = read_workbook(self.paths["corrected"])
        self.assertEqual(float(sheets["班表"].cells["F5"].value), 3.0)
        self.assertEqual(float(sheets["班表"].cells["G5"].value), 1.0)
        self.assertEqual(int(sheets["班表"].cells["H5"].value), 2)
        self.assertIn("COR-1210-001", sheets["班表"].cells["L5"].value)
        self.assertIn("COR-1210-001", sheets["日报"].cells["J5"].value)

    def test_sync_merged_chart_uses_two_series(self):
        charts = chart_pairs(self.paths["initial"])["同步报表"]
        self.assertEqual(len(charts), 2)
        self.assertEqual(charts[0].points, {0: 4.0})
        self.assertEqual(charts[1].points, {0: 2.0})

    def test_appended_shift_rebuilds_daily_and_shift_views(self):
        _archive, sheets, _ = read_workbook(self.paths["appended"])
        # The new normal shift appears once, with 4 effective hours.
        self.assertEqual(sheets["班表"].cells["A6"].value, "2026-12-09-N")
        self.assertEqual(float(sheets["班表"].cells["F6"].value), 4.0)
        self.assertEqual(float(sheets["日报"].cells["C5"].value), 1.5)
        self.assertEqual(float(sheets["日报"].cells["C6"].value), 3.5)
        self.assertEqual(float(sheets["日报"].cells["C7"].value), 2.0)
        self.assertEqual(int(sheets["日报"].cells["D6"].value), 1)


class TestModelBoundaries(unittest.TestCase):
    """Small synthetic cases that pin the business rules."""

    def test_event_outside_shift_is_pending(self):
        shift, records = scenario_records()
        report = build_report(
            version="outside",
            shifts=(shift,),
            device_records=records,
            events=(
                PhysicalEvent(
                    "EV-OUT",
                    datetime(2026, 12, 9, 3, 0, tzinfo=ZoneInfo("Asia/Shanghai")),
                    "班外事件",
                ),
            ),
            submissions=(
                IncidentSubmission(
                    "SUB-OUT",
                    "EV-OUT",
                    datetime(2026, 12, 9, 3, 5, tzinfo=ZoneInfo("Asia/Shanghai")),
                    datetime(2026, 12, 9, 3, 0, tzinfo=ZoneInfo("Asia/Shanghai")),
                    "原件",
                ),
            ),
        )
        line = report.event_lines[0]
        self.assertFalse(line.confirmed)
        self.assertEqual(line.reason, "无对应班次")

    def test_oral_only_event_never_confirms(self):
        shift, records = scenario_records()
        report = build_report(
            version="oral",
            shifts=(shift,),
            device_records=records,
            events=(
                PhysicalEvent(
                    "EV-ORAL",
                    datetime(2026, 12, 8, 22, 30, tzinfo=ZoneInfo("Asia/Shanghai")),
                    "口述",
                    observed=False,
                ),
            ),
            submissions=(),
        )
        self.assertFalse(report.event_lines[0].confirmed)
        self.assertEqual(report.event_lines[0].reason, "仅有口头说明，无观测佐证")

    def test_shift_hours_never_total_stop_time(self):
        shift, records = scenario_records()
        report = build_report(
            version="hours",
            shifts=(shift,),
            device_records=records,
            events=(),
            submissions=(),
        )
        self.assertEqual(report.total_hours(), 3.0)
        self.assertEqual(report.shift_lines[0].stop_hours, 1.0)


if __name__ == "__main__":
    unittest.main()
