"""Tests for the device bay gantry record registry.

All timestamps come from fictional device clocks.
"""

from datetime import datetime, timezone

import pytest

from device_bay import DeviceBay, GantryRecord, Precision


def make_bay() -> DeviceBay:
    bay = DeviceBay()
    bay.register_region("vendor-b", "Asia/Shanghai")
    return bay


class TestRawParsing:
    def test_full_precision_with_offset(self):
        record = GantryRecord("r1", "vendor-b", "20260401000715+0800")
        assert record.precision is Precision.SECOND
        assert record.is_precise
        assert record.has_offset

    def test_year_month_only(self):
        record = GantryRecord("r2", "vendor-a", "202603")
        assert record.precision is Precision.MONTH
        assert not record.is_precise
        assert not record.has_offset

    def test_legacy_partial_components(self):
        record = GantryRecord("r3", "vendor-a", "2026033123")
        assert record.precision is Precision.HOUR
        assert not record.has_offset

    def test_invalid_raw_rejected(self):
        with pytest.raises(ValueError):
            GantryRecord("r4", "vendor-a", "2026-03-31")
        with pytest.raises(ValueError):
            GantryRecord("r5", "vendor-a", "202613")  # month 13


class TestDicomRoundTrip:
    def test_offset_and_precision_preserved(self):
        raw = "20260331233045+0800"
        assert GantryRecord("r1", "vendor-b", raw).to_dicom() == raw

    def test_year_month_preserved(self):
        assert GantryRecord("r2", "vendor-a", "202603").to_dicom() == "202603"

    def test_legacy_partial_preserved_without_offset(self):
        raw = "2026033123"
        record = GantryRecord("r3", "vendor-a", raw)
        assert record.to_dicom() == raw
        assert not record.has_offset

    def test_fractional_seconds_preserved(self):
        raw = "20260331233045.123+0800"
        assert GantryRecord("r4", "vendor-b", raw).to_dicom() == raw


class TestUtcMonthQuery:
    def test_local_month_start_may_fall_in_previous_utc_month(self):
        bay = make_bay()
        # Just past local month end: 2026-04-01 00:07:15 +08:00
        # is 2026-03-31 16:07:15 UTC.
        bay.add_record(GantryRecord("late-march", "vendor-b", "20260401000715+0800"))
        bay.add_record(GantryRecord("april", "vendor-b", "20260402000000+0800"))

        march = bay.query_utc_month(2026, 3)
        assert [e.record_id for e in march.confirmed] == ["late-march"]
        assert march.confirmed[0].utc_instant == datetime(
            2026, 3, 31, 16, 7, 15, tzinfo=timezone.utc
        )

        april = bay.query_utc_month(2026, 4)
        assert [e.record_id for e in april.confirmed] == ["april"]

    def test_confirmed_list_is_time_ordered(self):
        bay = make_bay()
        bay.add_record(GantryRecord("b", "vendor-b", "20260310000000+0800"))
        bay.add_record(GantryRecord("a", "vendor-b", "20260301000000+0000"))
        bay.add_record(GantryRecord("c", "vendor-b", "20260310120000+0800"))
        report = bay.query_utc_month(2026, 3)
        assert [e.record_id for e in report.confirmed] == ["a", "b", "c"]

    def test_year_month_records_listed_separately(self):
        bay = make_bay()
        bay.register_region("vendor-a", "Asia/Shanghai")
        bay.add_record(GantryRecord("ym-mar", "vendor-a", "202603"))
        bay.add_record(GantryRecord("ym-apr", "vendor-a", "202604"))
        bay.add_record(GantryRecord("ym-jun", "vendor-a", "202606"))

        march = bay.query_utc_month(2026, 3)
        assert march.confirmed == []
        # March itself, and April which may start in March UTC.
        assert [e.record_id for e in march.boundary] == ["ym-mar", "ym-apr"]
        assert march.insufficient == []

    def test_missing_offset_and_region_is_insufficient_evidence(self):
        bay = make_bay()
        bay.add_record(GantryRecord("no-tz", "vendor-x", "20260315233045"))
        bay.add_record(GantryRecord("ym-no-tz", "vendor-x", "202603"))

        report = bay.query_utc_month(2026, 3)
        assert report.confirmed == []
        assert report.boundary == []
        assert [e.record_id for e in report.insufficient] == ["no-tz", "ym-no-tz"]

    def test_region_record_supplies_missing_offset(self):
        bay = make_bay()
        bay.register_region("vendor-c", "Asia/Tokyo")
        # Local 2026-04-01 00:30:00 JST is 2026-03-31 15:30:00 UTC.
        bay.add_record(GantryRecord("jst", "vendor-c", "20260401003000"))

        march = bay.query_utc_month(2026, 3)
        assert [e.record_id for e in march.confirmed] == ["jst"]
        assert march.confirmed[0].utc_instant == datetime(
            2026, 3, 31, 15, 30, tzinfo=timezone.utc
        )

    def test_record_level_region_overrides_vendor_region(self):
        bay = make_bay()
        bay.register_region("vendor-x", "UTC")
        # With the vendor's UTC region this would be an April record; the
        # record's own region (JST) places it in March UTC instead.
        bay.add_record(
            GantryRecord(
                "own-region", "vendor-x", "20260401003000", region="Asia/Tokyo"
            )
        )
        march = bay.query_utc_month(2026, 3)
        assert [e.record_id for e in march.confirmed] == ["own-region"]
        assert march.confirmed[0].utc_instant == datetime(
            2026, 3, 31, 15, 30, tzinfo=timezone.utc
        )


class TestLocalMonthReview:
    def test_review_originals_by_declared_local_month(self):
        bay = make_bay()
        bay.add_record(
            GantryRecord("r1", "vendor-b", "20260401000715+0800",
                         declared_local_month="2026-04")
        )
        bay.add_record(
            GantryRecord("r2", "vendor-a", "202604",
                         declared_local_month="202604")
        )
        bay.add_record(
            GantryRecord("r3", "vendor-a", "202603",
                         declared_local_month="202603")
        )

        entries = bay.query_local_month("2026-04")
        assert [e.record_id for e in entries] == ["r1", "r2"]
        assert entries[0].raw == "20260401000715+0800"
        assert entries[1].original_raw == "202604"


class TestCorrections:
    def test_late_correction_updates_monthly_query(self):
        bay = make_bay()
        bay.add_record(GantryRecord("r1", "vendor-b", "20260315233045+0800"))
        bay.apply_correction("r1", "20260320233045+0800")

        report = bay.query_utc_month(2026, 3)
        assert [e.record_id for e in report.confirmed] == ["r1"]
        assert report.confirmed[0].utc_instant == datetime(
            2026, 3, 20, 15, 30, 45, tzinfo=timezone.utc
        )
        assert report.confirmed[0].raw == "20260320233045+0800"

    def test_correction_can_move_record_across_months(self):
        bay = make_bay()
        bay.add_record(GantryRecord("r1", "vendor-b", "20260331233045+0800"))
        bay.apply_correction("r1", "20260401233045+0800")

        march = bay.query_utc_month(2026, 3)
        assert [e.record_id for e in march.confirmed] == []
        april = bay.query_utc_month(2026, 4)
        assert [e.record_id for e in april.confirmed] == ["r1"]

    def test_published_report_and_original_time_remain_reopenable(self):
        bay = make_bay()
        bay.add_record(GantryRecord("r1", "vendor-b", "20260315233045+0800"))
        published = bay.publish_monthly_report(2026, 3)
        assert published.confirmed[0].raw == "20260315233045+0800"

        bay.apply_correction("r1", "20260320233045+0800")

        # The live query reflects the correction...
        live = bay.query_utc_month(2026, 3)
        assert live.confirmed[0].raw == "20260320233045+0800"

        # ...while the published report and the original time reopen as they were.
        reopened = bay.published_report(2026, 3)
        assert reopened.confirmed[0].raw == "20260315233045+0800"
        assert reopened.confirmed[0].utc_instant == datetime(
            2026, 3, 15, 15, 30, 45, tzinfo=timezone.utc
        )
        assert bay.get("r1").original_raw == "20260315233045+0800"

    def test_correction_keeps_dicom_round_trip_fidelity(self):
        bay = make_bay()
        bay.add_record(GantryRecord("r1", "vendor-a", "202603"))
        bay.apply_correction("r1", "202604")
        record = bay.get("r1")
        assert record.to_dicom() == "202604"
        assert record.original_raw == "202603"
        assert record.precision is Precision.MONTH
        assert not record.has_offset

    def test_unpublished_month_raises(self):
        bay = make_bay()
        with pytest.raises(KeyError):
            bay.published_report(2026, 3)
