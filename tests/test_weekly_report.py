###############################################################################
#
# Tests for the weekly report store.
#
# SPDX-License-Identifier: BSD-2-Clause
#
###############################################################################

import os
import resource
import shutil
import tempfile
import unittest
import zipfile
from datetime import date, timedelta

from weekly_report import (
    Action,
    IngestStatus,
    PublicationInterrupted,
    ResultStatus,
    Submission,
    ValidationError,
    WeeklyReportStore,
    WorkbookIntegrityError,
    classify,
)


WEEK = "2026-W50"
MONDAY = date(2026, 12, 7)
VALID_FROM = date(2026, 1, 1)
VALID_TO = date(2026, 12, 31)


def submission(
    document_id,
    ticket_no,
    day,
    numerator,
    denominator,
    *,
    revision=1,
    action=Action.SUBMIT,
    approved=True,
    valid_from=VALID_FROM,
    valid_to=VALID_TO,
):
    return Submission(
        document_id=document_id,
        revision=revision,
        ticket_no=ticket_no,
        valid_from=valid_from,
        valid_to=valid_to,
        service_date=day,
        numerator=numerator,
        denominator=denominator,
        action=action,
        approved=approved,
    )


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="weekly-report-test-")
        self.path = os.path.join(self.root, "report.sqlite")
        self.store = WeeklyReportStore(self.path, batch_size=500)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.root, ignore_errors=True)


class TestClassification(unittest.TestCase):
    def test_actual_values(self):
        self.assertIs(classify(5, 10, 3), ResultStatus.OK)
        self.assertIs(classify(0, 10, 3), ResultStatus.TRUE_ZERO)
        self.assertIs(classify(0, 0, 3), ResultStatus.NOT_COMPUTABLE)
        self.assertIs(classify(0, 0, 0), ResultStatus.NO_DATA)

    def test_true_zero_is_not_missing_data(self):
        self.assertEqual(classify(0, 10, 3).value, "true_zero")
        self.assertEqual(classify(0, 0, 0).value, "no_data")


class TestIdentityAndRevision(StoreTestCase):
    def test_same_ticket_number_with_different_validity_is_a_different_qualification(self):
        # Two tickets can share a number but have different validity periods.
        # The old ticket's value must not be attributed to the newer ticket.
        self.store.ingest(
            submission("doc-old", "T-100", MONDAY, 4, 5)
        )
        self.store.ingest(
            submission(
                "doc-new",
                "T-100",
                MONDAY,
                1,
                5,
                valid_from=date(2026, 6, 1),
                valid_to=date(2027, 5, 31),
            )
        )
        week = self.store.query_week(WEEK)
        self.assertEqual(week.numerator, 5)
        self.assertEqual(week.denominator, 10)
        self.assertEqual(week.detail_count, 2)

        details = list(self.store.iter_details(self.store.publish(WEEK).version))
        self.assertEqual(len(details), 2)
        self.assertEqual(
            {(item.ticket_no, item.numerator) for item in details},
            {("T-100", 4), ("T-100", 1)},
        )

    def test_older_resend_keeps_the_original_ledger(self):
        first = self.store.ingest(submission("doc1", "T-1", MONDAY, 3, 4))
        self.assertEqual(first.status, IngestStatus.ACCEPTED)

        again = self.store.ingest(
            submission("doc1", "T-1", MONDAY, 3, 4, revision=1)
        )
        self.assertEqual(again.status, IngestStatus.IGNORED_OLDER)

        stale = self.store.ingest(
            submission("doc1", "T-1", MONDAY, 1, 4, revision=1)
        )
        self.assertEqual(stale.status, IngestStatus.IGNORED_OLDER)
        self.assertEqual(self.store.query_week(WEEK).numerator, 3)

    def test_newer_revision_replaces_the_identity_value(self):
        self.store.ingest(submission("doc1", "T-1", MONDAY, 3, 4, revision=1))
        self.store.ingest(submission("doc1", "T-1", MONDAY, 2, 4, revision=2))
        week = self.store.query_week(WEEK)
        self.assertEqual(week.numerator, 2)
        self.assertEqual(week.denominator, 4)
        self.assertEqual(week.detail_count, 1)


class TestRevokeRestore(StoreTestCase):
    def test_approved_revoke_removes_it_from_summary_and_details(self):
        self.store.ingest(submission("doc1", "T-1", MONDAY, 4, 5))
        self.store.ingest(submission("doc2", "T-2", MONDAY, 3, 5))

        before = self.store.publish(WEEK)
        values_before = self.store.read_values(before.version)
        self.assertEqual(values_before["weekly"]["numerator"], 7)
        self.assertEqual(sum(1 for _ in self.store.iter_details(before.version)), 2)

        self.store.ingest(
            submission(
                "doc1", "T-1", MONDAY, 0, 0, revision=2, action=Action.REVOKE
            )
        )
        self.assertEqual(self.store.query_week(WEEK).numerator, 3)
        self.assertEqual(self.store.query_week(WEEK).detail_count, 1)

        after = self.store.publish(WEEK)
        self.assertEqual(sum(1 for _ in self.store.iter_details(after.version)), 1)
        self.assertEqual(self.store.read_values(after.version)["weekly"]["numerator"], 3)

        # The older publication keeps its own numbers and details.
        old = self.store.read_values(before.version)
        self.assertEqual(old["weekly"]["numerator"], 7)
        self.assertEqual(self.store.detail_count(before.version), 2)

    def test_unapproved_revoke_and_restore_dont_change_the_ledger(self):
        self.store.ingest(submission("doc1", "T-1", MONDAY, 4, 5))
        result = self.store.ingest(
            submission(
                "doc1",
                "T-1",
                MONDAY,
                0,
                0,
                revision=2,
                action=Action.REVOKE,
                approved=False,
            )
        )
        self.assertEqual(result.status, IngestStatus.IGNORED_UNAPPROVED)
        self.assertEqual(self.store.query_week(WEEK).numerator, 4)

        self.store.ingest(
            submission(
                "doc1",
                "T-1",
                MONDAY,
                0,
                0,
                revision=3,
                action=Action.RESTORE,
                approved=False,
            )
        )
        self.assertEqual(self.store.query_week(WEEK).numerator, 4)

    def test_approved_restore_brings_back_the_original_value(self):
        self.store.ingest(submission("doc1", "T-1", MONDAY, 4, 5))
        self.store.ingest(
            submission(
                "doc1", "T-1", MONDAY, 0, 0, revision=2, action=Action.REVOKE
            )
        )
        self.store.ingest(
            submission(
                "doc1", "T-1", MONDAY, 0, 0, revision=3, action=Action.RESTORE
            )
        )
        week = self.store.query_week(WEEK)
        self.assertEqual(week.numerator, 4)
        self.assertEqual(week.denominator, 5)
        self.assertEqual(week.detail_count, 1)

        latest = self.store.publish(WEEK)
        self.assertEqual(sum(1 for _ in self.store.iter_details(latest.version)), 1)


class TestPublicationConsistency(StoreTestCase):
    def test_daily_weekly_values_and_workbook_share_one_version(self):
        self.store.ingest(submission("doc1", "T-1", MONDAY, 4, 5))
        self.store.ingest(submission("doc2", "T-2", MONDAY + timedelta(days=1), 2, 5))
        publication = self.store.publish(WEEK)

        values = self.store.read_values(publication.version)
        day = self.store.query_day(MONDAY)
        week = self.store.query_week(WEEK)

        self.assertEqual(day.version, publication.version)
        self.assertEqual(week.version, publication.version)
        self.assertEqual(values["weekly"]["version"], publication.version)
        for daily in values["daily"]:
            self.assertEqual(daily["version"], publication.version)

        self.assertEqual(day.numerator, 4)
        self.assertEqual(week.numerator, 6)
        self.assertEqual(values["weekly"]["numerator"], 6)
        self.assertEqual(sum(item["numerator"] for item in values["daily"]), 6)

        path = self.store.open_workbook(publication.version)
        with zipfile.ZipFile(path) as archive:
            self.assertIsNone(archive.testzip())

    def test_week_summary_doesnt_count_a_revoked_qualification_missing_from_details(self):
        # This is the reported failure: a stale weekly cache counts a
        # qualification that the detail table no longer has.
        self.store.ingest(submission("doc1", "T-1", MONDAY, 4, 5))
        first = self.store.publish(WEEK)

        self.store.ingest(
            submission(
                "doc1", "T-1", MONDAY, 0, 0, revision=2, action=Action.REVOKE
            )
        )
        # Querying with no explicit version must not return the stale first
        # publication: it would disagree with the detail table and with the
        # live daily value.
        week = self.store.query_week(WEEK)
        self.assertEqual(week.detail_count, 0)
        self.assertEqual(week.numerator, 0)
        self.assertEqual(week.denominator, 0)
        self.assertIs(week.status, ResultStatus.NO_DATA)

        second = self.store.publish(WEEK)
        self.assertEqual(self.store.detail_count(second.version), 0)
        self.assertEqual(
            self.store.read_values(second.version)["weekly"]["numerator"], 0
        )

        # The old version stays internally consistent when read explicitly.
        self.assertEqual(self.store.detail_count(first.version), 1)
        self.assertEqual(self.store.read_values(first.version)["weekly"]["numerator"], 4)

    def test_explicit_version_pins_daily_weekly_and_details_to_that_version(self):
        self.store.ingest(submission("doc1", "T-1", MONDAY, 4, 5))
        first = self.store.publish(WEEK)
        self.store.ingest(submission("doc2", "T-2", MONDAY, 3, 5))
        second = self.store.publish(WEEK)

        self.assertEqual(self.store.query_day(MONDAY, version=first.version).numerator, 4)
        self.assertEqual(self.store.query_week(WEEK, version=first.version).numerator, 4)
        self.assertEqual(self.store.detail_count(first.version), 1)

        self.assertEqual(self.store.query_day(MONDAY, version=second.version).numerator, 7)
        self.assertEqual(self.store.query_week(WEEK, version=second.version).numerator, 7)
        self.assertEqual(self.store.detail_count(second.version), 2)

    def test_county_values_are_actual_numerator_denominator_and_status(self):
        self.store.ingest(submission("doc1", "T-1", MONDAY, 0, 4))
        self.store.ingest(submission("doc2", "T-2", MONDAY + timedelta(days=1), 0, 0))
        pub = self.store.publish(WEEK)

        monday = self.store.query_day(MONDAY, version=pub.version)
        self.assertIs(monday.status, ResultStatus.TRUE_ZERO)
        self.assertEqual((monday.numerator, monday.denominator), (0, 4))
        self.assertEqual(monday.ratio, 0.0)

        tuesday = self.store.query_day(MONDAY + timedelta(days=1), version=pub.version)
        self.assertIs(tuesday.status, ResultStatus.NOT_COMPUTABLE)
        self.assertEqual((tuesday.numerator, tuesday.denominator), (0, 0))
        self.assertIsNone(tuesday.ratio)

        wednesday = self.store.query_day(MONDAY + timedelta(days=2), version=pub.version)
        self.assertIs(wednesday.status, ResultStatus.NO_DATA)
        self.assertIsNone(wednesday.ratio)


class TestSealing(StoreTestCase):
    def test_sealed_day_stays_readable_when_later_submissions_are_paused(self):
        self.store.ingest(submission("doc1", "T-1", MONDAY, 4, 5))
        sealed = self.store.seal_day(MONDAY)
        self.assertIs(sealed.status, ResultStatus.OK)
        self.assertEqual(sealed.numerator, 4)

        result = self.store.ingest(
            submission("doc2", "T-2", MONDAY, 2, 5, revision=1)
        )
        self.assertEqual(result.status, IngestStatus.PAUSED)
        self.assertGreaterEqual(self.store.paused_count(MONDAY), 1)

        day = self.store.query_day(MONDAY)
        self.assertIs(day.status, ResultStatus.OK)
        self.assertEqual(day.numerator, 4)
        self.assertEqual(day.denominator, 5)
        self.assertTrue(day.sealed)

        week = self.store.query_week(WEEK)
        self.assertEqual(week.numerator, 4)
        self.assertEqual(week.sealed_day_count, 1)

        publication = self.store.publish(WEEK)
        values = self.store.read_values(publication.version)
        self.assertEqual(values["weekly"]["numerator"], 4)
        monday = [item for item in values["daily"] if item["day"] == MONDAY.isoformat()][0]
        self.assertTrue(monday["sealed"])
        self.assertEqual(monday["numerator"], 4)

    def test_seal_uses_the_latest_ready_publication_version(self):
        self.store.ingest(submission("doc1", "T-1", MONDAY, 4, 5))
        first = self.store.publish(WEEK)
        self.store.ingest(
            submission("doc2", "T-2", MONDAY, 4, 5, revision=2)
        )
        second = self.store.publish(WEEK)

        sealed = self.store.seal_day(MONDAY)
        self.assertEqual(sealed.numerator, 8)
        self.assertEqual(sealed.denominator, 10)
        self.assertEqual(sealed.detail_count, 2)
        self.assertEqual(sum(1 for _ in self.store.iter_sealed_details(MONDAY)), 2)

        latest = self.store.read_values(second.version)
        self.assertEqual(latest["weekly"]["numerator"], 8)
        self.assertEqual(latest["weekly"]["detail_count"], 2)

    def test_sealing_many_days_doesnt_accumulate_bodies_in_memory(self):
        # Sealed bodies are written to disk by SQL, not kept in Python.
        self.store.ingest(submission("doc1", "T-1", MONDAY, 1, 2))
        baseline = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss

        for offset in range(1, 8):
            day = MONDAY + timedelta(days=offset)
            self.store.ingest(submission(f"doc-{offset}", f"T-{offset}", day, 1, 2))
            self.store.seal_day(day)

        after = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        self.assertLess(after - baseline, 16 * 1024 * 1024)

    def test_sealed_at_is_recorded(self):
        self.store.ingest(submission("doc1", "T-1", MONDAY, 4, 5))
        sealed = self.store.seal_day(MONDAY)
        self.assertTrue(sealed.sealed_at)
        self.assertEqual([item.day for item in self.store.sealed_days(WEEK)], [MONDAY])


class TestInterruptedPublication(StoreTestCase):
    def _seed_two_versions(self):
        self.store.ingest(submission("doc1", "T-1", MONDAY, 4, 5))
        first = self.store.publish(WEEK)
        self.store.ingest(submission("doc2", "T-2", MONDAY, 1, 5))
        return first

    def test_interruption_leaves_the_old_version_complete(self):
        first = self._seed_two_versions()
        first_path = self.store.open_workbook(first.version)

        with self.assertRaises(PublicationInterrupted):
            self.store.publish(WEEK, fail_after="snapshot")
        with self.assertRaises(PublicationInterrupted):
            self.store.publish(WEEK, fail_after="workbook")
        with self.assertRaises(PublicationInterrupted):
            self.store.publish(WEEK, fail_after="before_ready")

        # The old workbook is untouched and still complete.
        self.assertEqual(self.store.open_workbook(first.version), first_path)
        values = self.store.read_values(first.version)
        self.assertEqual(values["weekly"]["numerator"], 4)
        self.assertEqual(self.store.detail_count(first.version), 1)

        # Building rows are invisible to readers.
        self.assertEqual(
            [pub.version for pub in self.store.publications(WEEK)], [first.version]
        )

    def test_half_written_workbook_is_never_paired_with_new_daily_values(self):
        first = self._seed_two_versions()
        with self.assertRaises(PublicationInterrupted):
            self.store.publish(WEEK, fail_after="before_ready")

        # The default readable view falls back to the live snapshot, which
        # still has a consistent daily and weekly value.
        day = self.store.query_day(MONDAY)
        week = self.store.query_week(WEEK)
        self.assertEqual(week.numerator, 5)
        totals = sum(item.numerator for item in week.days)
        self.assertEqual(totals, 5)
        self.assertEqual(day.numerator, 5)
        self.assertEqual(day.version, week.version)

        latest = self.store.publish(WEEK)
        self.assertEqual(latest.ledger_seq, self.store.read_values(latest.version)["ledger_seq"])
        self.assertEqual(self.store.read_values(latest.version)["weekly"]["numerator"], 5)

    def test_reopening_after_a_crash_marks_building_versions_failed(self):
        self.store.ingest(submission("doc1", "T-1", MONDAY, 4, 5))
        first = self.store.publish(WEEK)

        # Simulate a process death after a building row was committed.
        conn = self.store._connection()
        conn.execute(
            """
            INSERT INTO publications (week, status, ledger_seq, created_at)
            VALUES (?, 'building', 1, '2026-12-10T00:00:00+00:00')
            """,
            (WEEK,),
        )
        self.store.close()

        self.store = WeeklyReportStore(self.path)
        self.assertEqual(
            [pub.version for pub in self.store.publications(WEEK)], [first.version]
        )
        self.assertEqual(self.store.open_workbook(first.version), first.path)

    def test_tampered_workbook_is_rejected(self):
        self.store.ingest(submission("doc1", "T-1", MONDAY, 4, 5))
        publication = self.store.publish(WEEK)
        with open(publication.path, "r+b") as handle:
            handle.write(b"corrupt")
        with self.assertRaises(WorkbookIntegrityError):
            self.store.open_workbook(publication.version)


class TestStreamingIngest(StoreTestCase):
    def test_hundreds_of_thousands_of_corrections_stay_under_the_memory_cap(self):
        count = 120000

        def corrections():
            for index in range(count):
                yield submission(
                    f"doc-{index}",
                    f"T-{index}",
                    MONDAY,
                    1,
                    1,
                    revision=1,
                )

        before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        result = self.store.ingest_many(corrections())
        after = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss

        self.assertEqual(result["accepted"], count)
        self.assertEqual(self.store.query_week(WEEK).detail_count, count)
        self.assertEqual(self.store.query_week(WEEK).numerator, count)

        # macOS reports ru_maxrss in bytes.  160 MiB is the hard cap.
        self.assertLess(after, 160 * 1024 * 1024)
        self.assertLess(after - before, 160 * 1024 * 1024)

    def test_streaming_details_can_be_read_without_a_full_list(self):
        self.store.ingest_many(
            submission(f"doc-{index}", f"T-{index}", MONDAY, 1, 1)
            for index in range(2000)
        )
        publication = self.store.publish(WEEK)
        iterator = self.store.iter_details(publication.version, batch_size=100)
        first = next(iterator)
        self.assertEqual(first.version, publication.version)
        self.assertEqual(self.store.detail_count(publication.version), 2000)


class TestCrossDayCorrection(StoreTestCase):
    def test_moving_a_correction_to_another_day_leaves_no_duplicate(self):
        self.store.ingest(submission("doc1", "T-1", MONDAY, 2, 4))
        # A revision that corrects the service date moves the qualification.
        self.store.ingest(
            submission("doc1", "T-1", MONDAY + timedelta(days=1), 2, 4, revision=2)
        )

        monday = self.store.query_day(MONDAY)
        self.assertIs(monday.status, ResultStatus.NO_DATA)
        tuesday = self.store.query_day(MONDAY + timedelta(days=1))
        self.assertEqual(tuesday.numerator, 2)
        self.assertEqual(tuesday.detail_count, 1)

        week = self.store.query_week(WEEK)
        self.assertEqual(week.numerator, 2)
        self.assertEqual(week.denominator, 4)
        self.assertEqual(week.detail_count, 1)

    def test_moving_a_correction_to_another_week_leaves_no_duplicate(self):
        self.store.ingest(submission("doc1", "T-1", MONDAY, 2, 4))
        next_week_day = MONDAY + timedelta(days=7)
        self.store.ingest(
            submission("doc1", "T-1", next_week_day, 2, 4, revision=2)
        )

        self.assertEqual(self.store.query_week(WEEK).detail_count, 0)
        other = self.store.query_week(next_week_day)
        self.assertEqual(other.detail_count, 1)
        self.assertEqual(other.numerator, 2)

        next_pub = self.store.publish(next_week_day)
        self.assertEqual(self.store.detail_count(next_pub.version), 1)
        this_pub = self.store.publish(WEEK)
        self.assertEqual(self.store.detail_count(this_pub.version), 0)


class TestValidation(StoreTestCase):
    def test_numerator_cant_exceed_denominator(self):
        with self.assertRaises(ValidationError):
            self.store.ingest(submission("doc1", "T-1", MONDAY, 6, 5))

    def test_service_date_must_be_inside_validity(self):
        with self.assertRaises(ValidationError):
            self.store.ingest(
                submission(
                    "doc1",
                    "T-1",
                    date(2027, 1, 2),
                    1,
                    2,
                    valid_from=date(2026, 1, 1),
                    valid_to=date(2026, 12, 31),
                )
            )

    def test_unknown_week_is_rejected(self):
        with self.assertRaises(ValidationError):
            self.store.query_week("2026-W54")

    def test_no_publication_is_reported(self):
        from weekly_report import NoPublicationError

        with self.assertRaises(NoPublicationError):
            self.store.latest_publication(WEEK)


if __name__ == "__main__":
    unittest.main()
