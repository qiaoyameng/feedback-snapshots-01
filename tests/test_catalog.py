"""Tests pinning the audited catalog-week scenario and the ledger rules."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from catalog.core import (
    CatalogLedger,
    DayKind,
    EventKind,
    FeedFile,
    FeedItem,
    FeedKind,
    ManualCorrection,
    PriceSet,
)
from catalog.render import parse_page, render_history, render_page
from catalog.scenario import build_ledger, summary

WORKDAY = DayKind.WORKDAY
WEEKEND = DayKind.WEEKEND


@pytest.fixture(scope="module")
def scenario():
    return build_ledger()


def _parsed(publication):
    return parse_page(render_page(publication))


def test_monday_release_keeps_workday_ten(scenario):
    r1 = scenario.releases["R1"]
    parsed = _parsed(r1)
    assert r1.day_kind is WORKDAY
    assert parsed["rows"]["A"]["formal"] == Decimal("10")
    assert parsed["rows"]["A"]["trial"] == Decimal("10.5")
    assert parsed["rows"]["A"]["adopted_column"] == "formal"
    assert parsed["rows"]["A"]["correction"] is None
    assert "B" in parsed["codes"]


def test_half_page_missing_b_does_not_revoke(scenario):
    events = [
        event
        for event in scenario.ledger.events
        if event.kind is EventKind.ABSENCE_IGNORED_PARTIAL
    ]
    assert any("B" in event.message and "H1" in event.message for event in events)

    r2 = scenario.releases["R2"]
    parsed = _parsed(r2)
    assert "B" in parsed["codes"]
    row_a = parsed["rows"]["A"]
    assert row_a["formal"] == Decimal("8")
    assert row_a["trial"] == Decimal("9.5")
    assert row_a["correction"] == "C1"
    assert "C1" in row_a["evidence"]


def test_unauthorized_full_feed_keeps_b_and_signed_eight(scenario):
    events = [
        event
        for event in scenario.ledger.events
        if event.kind is EventKind.REVOCATION_SKIPPED_UNAUTHORIZED
    ]
    assert any("B" in event.message and "F2" in event.message for event in events)

    r3 = scenario.releases["R3"]
    parsed = _parsed(r3)
    assert "B" in parsed["codes"]
    row_a = parsed["rows"]["A"]
    # Supplier feed now carries formal 9, but the signed correction 8 still wins.
    assert row_a["formal"] == Decimal("8")
    assert row_a["correction"] == "C1"
    assert "F2" in row_a["evidence"]
    assert "C1" in row_a["evidence"]
    assert "F2" in parsed["evidence"]


def test_b_leaves_only_in_authorized_full_release(scenario):
    r4 = scenario.releases["R4"]
    parsed = _parsed(r4)
    assert "B" not in parsed["codes"]
    assert parsed["rows"]["A"]["formal"] == Decimal("8")
    assert scenario.ledger.release_where_left("B") == "R4"

    revoked = [
        event
        for event in scenario.ledger.events
        if event.kind is EventKind.ITEM_REVOKED
    ]
    assert len(revoked) == 1
    assert "B" in revoked[0].message and "F4" in revoked[0].message


def test_b_present_in_both_earlier_publications(scenario):
    for release_id in ("R1", "R2", "R3"):
        assert "B" in _parsed(scenario.releases[release_id])["codes"]


def test_cancelling_correction_reveals_feed_nine(scenario):
    r5 = scenario.releases["R5"]
    parsed = _parsed(r5)
    row_a = parsed["rows"]["A"]
    assert row_a["formal"] == Decimal("9")
    assert row_a["trial"] == Decimal("9.5")
    assert row_a["correction"] is None
    assert "C1" not in row_a["evidence"]
    assert "F4" in row_a["evidence"]


def test_historical_pages_remain_openable_with_eight_and_basis(scenario):
    r2 = scenario.releases["R2"]
    html_text = render_page(r2)
    parsed = parse_page(html_text)
    assert parsed["rows"]["A"]["formal"] == Decimal("8")
    assert "C1" in parsed["evidence"]
    assert "周末人工订正" in parsed["evidence"]["C1"]
    # R3 likewise still displays the signed 8 that was in force then.
    assert _parsed(r2)["rows"]["A"]["formal"] == Decimal("8")
    r3_parsed = _parsed(scenario.releases["R3"])
    assert r3_parsed["rows"]["A"]["formal"] == Decimal("8")
    assert "周末人工订正" in r3_parsed["evidence"]["C1"]


def test_monday_ten_untouched_after_weekend_changes(scenario):
    r1 = scenario.releases["R1"]
    parsed = _parsed(r1)
    assert parsed["rows"]["A"]["formal"] == Decimal("10")
    assert r1.row("A").formal == Decimal("10")


def test_every_page_lists_both_columns_and_adopted_marker(scenario):
    for publication in scenario.ledger.publications:
        html_text = render_page(publication)
        assert 'data-column="formal"' in html_text
        assert 'data-column="trial"' in html_text
        for row in _parsed(publication)["rows"].values():
            assert row["adopted_column"] == "formal"


def test_history_index_lists_all_releases(scenario):
    html_text = render_history(scenario.ledger.publications)
    for release_id in ("R1", "R2", "R3", "R4", "R5"):
        assert f'data-release-id="{release_id}"' in html_text


def test_summary_names_r4_as_departure(scenario):
    text = summary()
    assert "B 实际离开的发布: R4" in text
    assert "R4" in text


def test_incremental_feed_never_revokes():
    ledger = CatalogLedger()
    ledger.ingest(
        FeedFile(
            "F0",
            FeedKind.FULL,
            date(2026, 12, 7),
            [FeedItem("X", {WORKDAY: PriceSet(Decimal("1"), Decimal("1"))})],
            authorize_absence_revocation=True,
        )
    )
    ledger.ingest(
        FeedFile(
            "I1",
            FeedKind.INCREMENTAL,
            date(2026, 12, 8),
            [FeedItem("Y", {WORKDAY: PriceSet(Decimal("2"), Decimal("2"))})],
        )
    )
    assert ledger.active_codes() == ("X", "Y")
    assert any(
        event.kind is EventKind.ABSENCE_IGNORED_PARTIAL for event in ledger.events
    )


def test_full_feed_without_authorization_keeps_absent_item():
    ledger = CatalogLedger()
    ledger.ingest(
        FeedFile(
            "F0",
            FeedKind.FULL,
            date(2026, 12, 7),
            [
                FeedItem("X", {WORKDAY: PriceSet(Decimal("1"), Decimal("1"))}),
                FeedItem("Y", {WORKDAY: PriceSet(Decimal("2"), Decimal("2"))}),
            ],
            authorize_absence_revocation=True,
        )
    )
    ledger.ingest(
        FeedFile(
            "F1",
            FeedKind.FULL,
            date(2026, 12, 8),
            [FeedItem("X", {WORKDAY: PriceSet(Decimal("3"), Decimal("3"))})],
            authorize_absence_revocation=False,
        )
    )
    assert ledger.active_codes() == ("X", "Y")


def test_correction_active_window():
    correction = ManualCorrection(
        "C9",
        "A",
        WEEKEND,
        Decimal("8"),
        date(2026, 12, 11),
        "basis",
        cancelled_on=date(2026, 12, 13),
    )
    assert not correction.active_on(date(2026, 12, 10))
    assert correction.active_on(date(2026, 12, 11))
    assert correction.active_on(date(2026, 12, 12))
    assert not correction.active_on(date(2026, 12, 13))


def test_duplicate_feed_and_release_rejected(scenario):
    duplicate_feed = scenario.ledger.feeds["F1"]
    with pytest.raises(ValueError):
        scenario.ledger.ingest(duplicate_feed)
    with pytest.raises(ValueError):
        scenario.ledger.publish("R1", date(2026, 12, 14), WORKDAY)
