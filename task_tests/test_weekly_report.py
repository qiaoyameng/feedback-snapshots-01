"""GSB1109-PERSONAL-62971 验收测试。

运行：

    .venv/bin/python -m unittest task_tests.test_weekly_report -v

覆盖题面全部硬性口径：
- 同分钟 A=0、B=4 + C 计划无读数 → 覆盖 2/3、中位 2；
- 补签把 B 改到次日（次日另有实测 10）→ 首日真零（1/2、中位 0），
  次日 2/2、中位 7，两天原件互不相同；
- 日/周双范围可复核，周池化中位在改期前后不变（5/6、中位 6）；
- 显式 0 与未交/空缺在模型和图表缓存层面严格区分；
- 补签只读取受影响的两个日分区与 W49 周滚动表；
- 台账只追加、更正幂等、重发不多算，旧 v1 文件哈希不变；
- 生成的工作簿图表缓存与单元格源数据逐点一致（含独立 XML 复核）。
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from weekly_report import seed  # noqa: E402
from weekly_report.ledger import ReleaseLedger  # noqa: E402
from weekly_report.model import (  # noqa: E402
    SubmissionStatus,
    TicketState,
    compute_day_stats,
    compute_week_stats,
    week_date_range,
)
from weekly_report.store import DateCorrectionSignoff, PartitionStore  # noqa: E402
from weekly_report.verifier import check_edition  # noqa: E402
import build_weekly_report as pipeline  # noqa: E402


class SampleNumbersTest(unittest.TestCase):
    def setUp(self) -> None:
        self.partitions = seed.build_seed_partitions()
        self.week_stats = compute_week_stats(seed.SAMPLE_WEEK, self.partitions)
        self.day_by_id = {p.day: p for p in self.partitions}

    def test_v1_sample_day_coverage_and_median(self) -> None:
        stats = compute_day_stats(self.day_by_id[seed.SAMPLE_DAY])
        self.assertEqual(stats.planned, 3)
        self.assertEqual(stats.measured, 2)
        self.assertEqual(stats.coverage_text, "2/3")
        self.assertAlmostEqual(stats.coverage_ratio, 2 / 3)
        self.assertEqual(stats.median, 2)
        self.assertEqual(stats.durations, [0, 4])
        self.assertEqual(stats.zero_count, 1)
        self.assertEqual(stats.no_reading_count, 1)
        self.assertEqual(stats.chart_value, 2)

    def test_same_minute_tickets_remain_distinct(self) -> None:
        day = self.day_by_id[seed.SAMPLE_DAY]
        self.assertEqual(len(day.tickets), 3)
        a, b, c = day.tickets
        self.assertEqual(
            (a.ticket_id, a.original_doc_id), ("WX-20261130-001", "YJ-20261130-A")
        )
        self.assertEqual(
            (b.ticket_id, b.original_doc_id), ("WX-20261130-002", "YJ-20261130-B")
        )
        self.assertEqual(a.minute_key, "2026-11-30 09:00")
        self.assertEqual(b.minute_key, "2026-11-30 09:00")
        self.assertEqual(a.duration, 0)
        self.assertIsInstance(a.duration, int)
        self.assertEqual(b.duration, 4)
        self.assertEqual(c.state, TicketState.PLANNED_NO_READING)
        self.assertIsNone(c.duration)
        self.assertFalse(c.has_reading)
        self.assertTrue(a.has_reading)

    def test_missing_report_day_has_no_chart_value(self) -> None:
        stats = compute_day_stats(self.day_by_id[seed.MISSING_REPORT_DAY])
        self.assertEqual(stats.submission, SubmissionStatus.NOT_SUBMITTED.value)
        self.assertIsNone(stats.planned)
        self.assertIsNone(stats.median)
        self.assertIsNone(stats.chart_value)
        self.assertEqual(stats.coverage_text, "—")

    def test_v1_week_scope(self) -> None:
        self.assertEqual((self.week_stats.planned, self.week_stats.measured), (6, 5))
        self.assertEqual(self.week_stats.coverage_text, "5/6")
        self.assertEqual(self.week_stats.durations, [0, 4, 6, 10, 12])
        self.assertEqual(self.week_stats.median, 6)
        monday, sunday = week_date_range(seed.SAMPLE_WEEK)
        self.assertEqual((monday, sunday), ("2026-11-30", "2026-12-06"))


class SignoffScopedAccessTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="gsb62971-store-"))
        self.store_dir = self.tmp / "store"
        partitions = seed.build_seed_partitions()
        rollups = seed.build_seed_rollups(partitions)
        memory_store = PartitionStore()
        for partition in partitions:
            memory_store.seed_day(partition)
        for rollup in rollups.values():
            memory_store.seed_week_rollup(rollup)
        memory_store.base_dir = self.store_dir
        memory_store.persist()

        self.other_files_before = {
            path: path.read_bytes()
            for path in (self.store_dir / "partitions").glob("*.json")
            if path.stem not in (seed.SAMPLE_DAY, seed.NEXT_DAY)
        }
        self.week_files_before = {
            path.name: path.read_bytes()
            for path in (self.store_dir / "weeks").glob("*.json")
            if path.stem != seed.SAMPLE_WEEK
        }

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_signoff_reads_only_affected_days_and_week(self) -> None:
        store = PartitionStore(self.store_dir)
        result = DateCorrectionSignoff(store).move_ticket(
            ticket_id="WX-20261130-002",
            from_date=seed.SAMPLE_DAY,
            to_date=seed.NEXT_DAY,
            signoff_id=seed.SIGNOFF_ID,
            approved_at=seed.SIGNOFF_APPROVED_AT,
            reason=seed.SIGNOFF_REASON,
        )
        self.assertEqual(
            result.accessed_keys,
            ["day:2026-11-30", "day:2026-12-01", "week:2026-W49"],
        )
        self.assertEqual(store.access_log, result.accessed_keys)

        corrected = PartitionStore(self.store_dir).load_all_days()
        stats_v2 = compute_week_stats(seed.SAMPLE_WEEK, corrected)
        d1 = next(compute_day_stats(p) for p in corrected if p.day == seed.SAMPLE_DAY)
        d2 = next(compute_day_stats(p) for p in corrected if p.day == seed.NEXT_DAY)

        self.assertEqual(
            (d1.planned, d1.measured, d1.coverage_text, d1.median), (2, 1, "1/2", 0)
        )
        self.assertEqual(
            (d2.planned, d2.measured, d2.coverage_text, d2.median), (2, 2, "2/2", 7)
        )
        self.assertEqual(d2.durations, [4, 10])

        moved_b = next(
            ticket
            for day in corrected
            for ticket in day.tickets
            if ticket.ticket_id == "WX-20261130-002"
        )
        self.assertEqual(moved_b.service_date, seed.NEXT_DAY)
        self.assertEqual(moved_b.original_doc_id, "YJ-20261130-B")
        self.assertIsNotNone(moved_b.correction)
        self.assertEqual(moved_b.correction.signoff_id, seed.SIGNOFF_ID)

        docs_d1 = {
            ticket.original_doc_id
            for day in corrected
            if day.day == seed.SAMPLE_DAY
            for ticket in day.tickets
        }
        docs_d2 = {
            ticket.original_doc_id
            for day in corrected
            if day.day == seed.NEXT_DAY
            for ticket in day.tickets
        }
        self.assertEqual(docs_d1, {"YJ-20261130-A", "YJ-PLAN-20261130-C"})
        self.assertEqual(docs_d2, {"YJ-20261201-E", "YJ-20261130-B"})
        self.assertTrue(docs_d1.isdisjoint(docs_d2))

        self.assertEqual(
            (stats_v2.planned, stats_v2.measured, stats_v2.median), (6, 5, 6)
        )

        # 无关日期分区与其他周滚动表的文件字节未被改动
        for path, before in self.other_files_before.items():
            self.assertEqual(path.read_bytes(), before, f"无关分区被改写: {path.name}")
        for name, before in self.week_files_before.items():
            path = self.store_dir / "weeks" / name
            self.assertEqual(path.read_bytes(), before, f"无关周滚动表被改写: {name}")

        rollup = json.loads(
            (self.store_dir / "weeks" / "2026-W49.json").read_text("utf-8")
        )
        self.assertEqual(rollup["planned"], 6)
        self.assertEqual(rollup["measured"], 5)
        self.assertEqual(rollup["median"], 6)


class LedgerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="gsb62971-ledger-"))
        self.ledger = ReleaseLedger(self.tmp / "release_ledger.json")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_publish_correction_resend_idempotent_counts(self) -> None:
        self.ledger.register_publish(
            release_id=seed.PUBLISH_ID_V1,
            week_id=seed.SAMPLE_WEEK,
            edition="v1",
            filename="v1.xlsx",
            sha256="a" * 64,
            created_at=seed.BUILD_TIME_V1,
            summary={},
        )
        correction_kwargs = dict(
            correction_id=seed.CORRECTION_ID,
            corrects_release_id=seed.PUBLISH_ID_V1,
            signoff_id=seed.SIGNOFF_ID,
            week_id=seed.SAMPLE_WEEK,
            edition="v2",
            filename="v2.xlsx",
            sha256="b" * 64,
            created_at=seed.BUILD_TIME_V2,
            summary={},
            reason="改期",
        )
        first = self.ledger.register_correction(**correction_kwargs)
        second = self.ledger.register_correction(**correction_kwargs)
        self.assertIs(first, second)
        self.ledger.record_resend(
            correction_id=seed.CORRECTION_ID, at=seed.LEDGER_TIME_RESEND
        )
        summary = self.ledger.summary()
        self.assertEqual(
            (summary.publish_count, summary.correction_count, summary.resend_count),
            (1, 1, 1),
        )

        reloaded = ReleaseLedger(self.tmp / "release_ledger.json")
        self.assertEqual(reloaded.summary().correction_count, 1)
        self.assertEqual(len(reloaded.entries), 3)


class EndToEndArtifactsTest(unittest.TestCase):
    """跑完整流水线到临时目录，并用独立复核器检查两个工作簿。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="gsb62971-e2e-"))
        cls.report = pipeline.run_pipeline(cls.tmp)

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_pipeline_all_checks_pass(self) -> None:
        failed = [c for c in self.report["checks"] if not c["ok"]]
        self.assertEqual(failed, [], json.dumps(failed, ensure_ascii=False, indent=2))
        self.assertTrue(self.report["all_passed"])

    def test_v1_and_v2_edition_checks(self) -> None:
        v1_path = self.tmp / pipeline.V1_FILENAME
        v2_path = self.tmp / pipeline.V2_FILENAME
        _, v1_checks = check_edition(v1_path, "v1")
        _, v2_checks = check_edition(v2_path, "v2")
        self.assertTrue(
            all(c.ok for c in v1_checks), [c.detail for c in v1_checks if not c.ok]
        )
        self.assertTrue(
            all(c.ok for c in v2_checks), [c.detail for c in v2_checks if not c.ok]
        )

    def test_artifacts_exist(self) -> None:
        for name in (
            pipeline.V1_FILENAME,
            pipeline.V2_FILENAME,
            "release_ledger.json",
            "verification_report.json",
            "verification_report.md",
        ):
            self.assertTrue((self.tmp / name).exists(), name)
        self.assertTrue(
            (self.tmp / "store" / "partitions" / "2026-11-30.json").exists()
        )
        self.assertTrue((self.tmp / "store" / "weeks" / "2026-W49.json").exists())

    def test_openpyxl_crosscheck_passed_or_skipped(self) -> None:
        status = self.report["openpyxl_crosscheck"].get("status")
        self.assertIn(status, ("passed", "skipped"))
        if status == "passed":
            self.assertEqual(self.report["openpyxl_crosscheck"]["report"]["errors"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
