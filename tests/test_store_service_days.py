"""
Tests for the store service-day ledger and monthly delivery report.

The important invariants here are temporal:

* a late upload stays on the actual delivery instant, not the upload date;
* a night shift belongs to the date its window opened;
* a fall-back day can contain the same displayed time twice, distinguished
  by the recorded UTC offset;
* an approved full-window closure removes the day from the denominator,
  while a store that simply received nothing stays in it with zero;
* reissuing a report never mutates the earlier revision; and
* the month boundary does not double-count a night shift.
"""

import sqlite3

import pytest

from datasette.app import Datasette
from datasette.store_service_days import (
    SAMPLE_DATASET,
    build_report,
    compare_reports,
    issue_report,
    load_report,
    reissue_report,
    sample_reports,
)


def _report(data, month="2026-11", **kwargs):
    return build_report(data, month, **kwargs)


def _day(report, store_id, service_date):
    for store in report["stores"]:
        if store["store_id"] != store_id:
            continue
        for day in store["days"]:
            if day["service_date"] == service_date:
                return day
    return None


def test_late_upload_returns_to_original_night_shift():
    # A's Monday 22:00 to Tuesday 02:00 shift is the service day Monday.
    # The 01:00 Tuesday receipt is uploaded a day late; it still belongs to
    # Monday and only appears once the revision after the upload is issued.
    official = _report(
        SAMPLE_DATASET,
        as_of="2026-11-03T12:00:00-05:00",
    )
    supplement = _report(
        SAMPLE_DATASET,
        as_of="2026-11-06T12:00:00-05:00",
    )
    day = _day(official, "A", "2026-11-02")
    assert day["status"] == "short"
    assert day["required_tickets"] == 1
    assert day["completed_tickets"] == 0
    # The receipt exists, but its upload is after the official cut-off.
    assert day["windows"][0]["receipts"] == []

    day_after = _day(supplement, "A", "2026-11-02")
    assert day_after["status"] == "met"
    assert day_after["completed_tickets"] == 1
    receipt = day_after["windows"][0]["receipts"][0]
    assert receipt["assigned_service_date"] == "2026-11-02"
    assert receipt["occurred_local"].startswith("2026-11-03T01:00:00")
    assert receipt["uploaded_at"] == "2026-11-04T14:00:00Z"
    assert receipt["counted"] is True


def test_operating_store_with_no_receipts_keeps_real_zero():
    report = _report(SAMPLE_DATASET, as_of="2026-11-03T12:00:00-05:00")
    day = _day(report, "A", "2026-11-02")
    day_after = _day(
        _report(SAMPLE_DATASET, as_of="2026-11-06T12:00:00-05:00"),
        "B",
        "2026-11-02",
    )
    assert day["operating"] is True
    assert day["completed_tickets"] == 0
    # The zero is a real zero: the store is in the denominator and the
    # shortfall is visible, rather than the store disappearing.
    assert day["store_id"] in {store["store_id"] for store in report["stores"]}
    assert day_after["status"] == "closed"


def test_dst_fall_back_two_same_display_times_keep_distinct_originals():
    report = _report(SAMPLE_DATASET, as_of="2026-11-06T12:00:00-05:00")
    day = _day(report, "B", "2026-11-01")
    window = day["windows"][0]
    assert window["required_tickets"] == 1
    assert window["completed_tickets"] == 1
    receipts = {r["receipt_id"]: r for r in window["receipts"]}
    assert set(receipts) == {
        "B-1101-R1",
        "B-1101-R2",
        "B-1101-R2-RESEND",
        "B-1101-R3",
    }
    early = receipts["B-1101-R1"]
    late = receipts["B-1101-R2"]
    assert early["display_time"] == "2026-11-01T01:30:00"
    assert late["display_time"] == "2026-11-01T01:30:00"
    assert early["occurred_at"] == "2026-11-01T05:30:00Z"
    assert late["occurred_at"] == "2026-11-01T06:30:00Z"
    assert early["utc_offset"] == "-04:00"
    assert late["utc_offset"] == "-05:00"
    assert early["physical_id"] == "B-1101-P1"
    assert late["physical_id"] == "B-1101-P2"
    assert receipts["B-1101-R3"]["physical_id"] == "B-1101-P3"
    # The -04:00 original is in the approved closure; only the -05:00
    # original(s) complete the promised ticket.
    assert early["in_closure"] == "B-CL-1101"
    assert early["counted"] is False
    assert late["counted"] is True
    assert day["met"] is True
    # Three uploaded rows, but only two physical originals: the resend
    # points at the same original and must not inflate completion.
    assert day["completed_tickets"] == 1
    assert len(late["physical_id"]) == len("B-1101-P2")


def test_resend_is_deduplicated_but_still_auditable():
    report = _report(SAMPLE_DATASET, as_of="2026-11-06T12:00:00-05:00")
    window = _day(report, "B", "2026-11-01")["windows"][0]
    ticket = window["tickets"][0]
    assert ticket["completed"] is True
    assert ticket["physical_ids"] == ["B-1101-P2", "B-1101-P3"]
    receipt_ids = {receipt["receipt_id"] for receipt in window["receipts"]}
    assert "B-1101-R2-RESEND" in receipt_ids
    assert window["completed_tickets"] == 1


def test_full_day_closure_removes_day_from_denominator_after_reissue():
    sample = sample_reports()
    official = sample["official"]
    supplement = sample["supplement"]
    assert official["summary"]["denominator"] == 3
    assert supplement["summary"]["denominator"] == 2
    assert official["summary"]["completed_tickets"] == 1
    assert supplement["summary"]["completed_tickets"] == 2
    assert official["summary"]["on_target"] is False
    assert supplement["summary"]["on_target"] is True

    before = _day(official, "B", "2026-11-02")
    after = _day(supplement, "B", "2026-11-02")
    assert before["operating"] is True
    assert before["status"] == "short"
    assert after["operating"] is False
    assert after["status"] == "closed"
    assert after["required_tickets"] == 0

    comparison = sample["comparison"]
    assert comparison["denominator"]["delta"] == -1
    assert comparison["completed_tickets"]["delta"] == 1
    day_changes = {(change["store_id"], change["service_date"]): change for change in comparison["days"]}
    assert day_changes[("B", "2026-11-02")]["left"]["status"] == "short"
    assert day_changes[("B", "2026-11-02")]["right"]["status"] == "closed"
    assert day_changes[("A", "2026-11-02")]["right"]["status"] == "met"


def test_reissue_keeps_old_revision_immutable():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        from datasette.store_service_days import _insert_dataset

        _insert_dataset(conn, SAMPLE_DATASET)
        official = issue_report(
            conn,
            "2026-11",
            issued_at="2026-11-03T12:00:00-05:00",
        )
        stored_before = load_report(conn, official["report_id"])
        supplement = reissue_report(
            conn,
            official["report_id"],
            issued_at="2026-11-06T12:00:00-05:00",
        )
        stored_after = load_report(conn, official["report_id"])
        assert stored_before == stored_after
        assert supplement["revision"] == 2
        assert supplement["supersedes_report_id"] == official["report_id"]
        assert load_report(conn, supplement["report_id"])["revision"] == 2
        assert compare_reports(conn, official["report_id"], supplement["report_id"])["denominator"]["delta"] == -1
    finally:
        conn.close()


def test_too_late_upload_falls_outside_window_not_into_next_shift():
    data = {
        "stores": [{"store_id": "A", "name": "A", "timezone": "America/New_York"}],
        "windows": [
            {
                "window_id": "A-1",
                "store_id": "A",
                "opens_at": "2026-10-26T22:00:00-04:00",
                "closes_at": "2026-10-27T02:00:00-04:00",
            },
            {
                "window_id": "A-2",
                "store_id": "A",
                "opens_at": "2026-10-27T22:00:00-04:00",
                "closes_at": "2026-10-28T02:00:00-04:00",
            },
        ],
        "tickets": [
            {
                "ticket_id": "A-1-T",
                "store_id": "A",
                "window_id": "A-1",
                "ticket_no": "A-1-01",
                "promised_at": "2026-10-26T22:00:00-04:00",
            }
        ],
        "receipts": [
            {
                "receipt_id": "outside",
                "store_id": "A",
                "window_id": "A-1",
                "ticket_no": "A-1-01",
                "occurred_at": "2026-10-27T03:00:00-04:00",
                "uploaded_at": "2026-10-28T09:00:00-04:00",
            }
        ],
    }
    report = _report(data, month="2026-10")
    day = _day(report, "A", "2026-10-26")
    assert day["completed_tickets"] == 0
    assert day["status"] == "short"
    outside = report["stores"][0]["outside_window_receipts"]
    assert outside[0]["receipt_id"] == "outside"
    assert outside[0]["outside_window"] is True
    # It must not leak into the next window.
    assert _day(report, "A", "2026-10-27")["completed_tickets"] == 0


def test_cross_month_night_shift_not_double_counted():
    data = {
        "stores": [{"store_id": "A", "name": "A", "timezone": "America/New_York"}],
        "windows": [
            {
                "window_id": "A-OCT31",
                "store_id": "A",
                "opens_at": "2026-10-31T22:00:00-04:00",
                "closes_at": "2026-11-01T02:00:00-04:00",
                "service_date": "2026-10-31",
            }
        ],
        "tickets": [
            {
                "ticket_id": "A-OCT31-T",
                "store_id": "A",
                "window_id": "A-OCT31",
                "ticket_no": "A-OCT31-01",
                "promised_at": "2026-10-31T22:00:00-04:00",
            }
        ],
        "receipts": [
            {
                "receipt_id": "A-OCT31-R",
                "store_id": "A",
                "window_id": "A-OCT31",
                "ticket_no": "A-OCT31-01",
                "occurred_at": "2026-11-01T01:00:00-04:00",
                "uploaded_at": "2026-11-01T08:00:00-05:00",
            }
        ],
    }
    october = _report(data, month="2026-10")
    november = _report(data, month="2026-11")
    assert _day(october, "A", "2026-10-31")["completed_tickets"] == 1
    assert november["summary"]["service_days"] == 0
    assert november["summary"]["operating_store_days"] == 0
    assert november["summary"]["completed_tickets"] == 0


def test_month_validation():
    with pytest.raises(ValueError):
        _report(SAMPLE_DATASET, month="2026-13")
    with pytest.raises(ValueError):
        _report(SAMPLE_DATASET, month="November")


async def test_memory_datasette_exposes_sample_and_report_routes():
    ds = Datasette(memory=True)
    await ds.invoke_startup()
    try:
        sample_response = await ds.client.get("/-/store-service-days/sample.json")
        assert sample_response.status_code == 200
        payload = sample_response.json()
        assert payload["ok"] is True
        assert payload["sample"]["official"]["summary"]["denominator"] == 3
        assert payload["sample"]["supplement"]["summary"]["denominator"] == 2
        html = await ds.client.get("/-/store-service-days/sample")
        assert html.status_code == 200
        assert "Store service-day sample" in html.text
    finally:
        ds.close()


async def test_database_report_roundtrip_and_routes(tmp_path):
    db_path = str(tmp_path / "ledger.db")
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    from datasette.store_service_days import _insert_dataset, ensure_schema

    ensure_schema(conn)
    _insert_dataset(conn, SAMPLE_DATASET)
    conn.commit()
    conn.close()

    ds = Datasette([db_path])
    await ds.invoke_startup()
    try:
        official = await ds.client.get("/-/store-service-days.json?month=2026-11&as_of=2026-11-03T12:00:00-05:00")
        assert official.status_code == 200
        assert official.json()["summary"]["denominator"] == 3

        issue = await ds.client.post(
            "/-/store-service-days/issue.json",
            json={"month": "2026-11", "issued_at": "2026-11-03T12:00:00-05:00"},
        )
        assert issue.status_code == 201
        report_id = issue.json()["report_id"]

        load = await ds.client.get(f"/-/store-service-days/reports/{report_id}.json")
        assert load.status_code == 200
        assert load.json()["summary"]["denominator"] == 3

        supplement = await ds.client.post(
            "/-/store-service-days/reissue.json",
            json={"report_id": report_id, "issued_at": "2026-11-06T12:00:00-05:00"},
        )
        assert supplement.status_code == 201
        new_id = supplement.json()["report_id"]

        listing = await ds.client.get("/-/store-service-days/reports.json")
        assert listing.status_code == 200
        revisions = [row["revision"] for row in listing.json()["reports"]]
        assert revisions == [1, 2]

        compare = await ds.client.get(f"/-/store-service-days/compare.json?compare={report_id},{new_id}")
        assert compare.status_code == 200
        assert compare.json()["denominator"]["delta"] == -1
    finally:
        ds.close()
