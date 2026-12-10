"""Tests for daily catalogs, frozen reports, recomputation and notifications."""

from datetime import date, datetime, timezone

import pytest

from gcsfs.daily_catalog import (
    CatalogError,
    ContentAddressedStore,
    DailyCatalog,
)

R = "bucket/R"
YESTERDAY = date(2026, 12, 10)
TODAY = date(2026, 12, 11)


class FixedClock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


def make_catalog(now=None):
    clock = FixedClock(
        now or datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)
    )
    return DailyCatalog(clock=clock)


def seed_history(catalog):
    """Replay: g1 published East yesterday, g2 published West today."""
    east_meta = catalog.register_metadata(
        R, "g1", "east", approved_at=YESTERDAY
    )
    catalog.present_object(
        YESTERDAY, R, "g1", b"generation-one-body", metadata_id=east_meta
    )

    west_meta = catalog.register_metadata(
        R, "g2", "west", approved_at=TODAY
    )
    catalog.present_object(
        TODAY, R, "g2", b"generation-two-body", metadata_id=west_meta
    )
    return east_meta, west_meta


def test_today_directory_shows_only_current_generation():
    catalog = make_catalog()
    seed_history(catalog)

    today_entries = catalog.list_catalog(TODAY)
    assert [(entry.generation, entry.region) for entry in today_entries] == [
        ("g2", "west")
    ]

    yesterday_entries = catalog.list_catalog(YESTERDAY)
    assert [entry.generation for entry in yesterday_entries] == ["g1"]


def test_resent_notification_leaves_trace_but_keeps_old_body_out_of_directory():
    catalog = make_catalog()
    seed_history(catalog)

    original = catalog.ingest_notification(
        notification_id="ntf-g1-original",
        path=R,
        generation="g1",
        body=b"generation-one-body",
        received_at=datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc),
    )
    redelivery = catalog.ingest_notification(
        notification_id="ntf-g1-original",
        path=R,
        generation="g1",
        body=b"generation-one-body",
        received_at=datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc),
    )

    # Both deliveries are traceable; the second is marked as a duplicate.
    assert redelivery.duplicate_of == original.receipt_id
    trace = catalog.notification_trace(notification_id="ntf-g1-original")
    assert [receipt.received_at.date() for receipt in trace] == [
        YESTERDAY,
        TODAY,
    ]
    assert catalog.open_notification_body(redelivery.receipt_id) == (
        b"generation-one-body"
    )

    # The re-sent g1 notification does not put g1 back into today's directory.
    today_entries = catalog.list_catalog(TODAY)
    assert [entry.generation for entry in today_entries] == ["g2"]


def test_frozen_report_keeps_original_attribution_after_correction():
    catalog = make_catalog()
    seed_history(catalog)
    frozen = catalog.publish_report(YESTERDAY)

    # Today the South-region correction for g1 is approved.
    catalog.register_metadata(
        R, "g1", "south", approved_at=TODAY, source="metadata-correction"
    )

    reopened = catalog.open_report(YESTERDAY)
    assert reopened.receipt_id == frozen.receipt_id
    g1_entry = reopened.entry_for(R)
    assert (g1_entry.generation, g1_entry.region) == ("g1", "east")

    # Re-publishing a historical day is rejected; the frozen report cannot move.
    with pytest.raises(CatalogError):
        catalog.publish_report(YESTERDAY)


def test_recomputed_report_uses_latest_evidence_without_mutating_frozen():
    catalog = make_catalog()
    seed_history(catalog)
    catalog.publish_report(YESTERDAY)
    catalog.register_metadata(R, "g1", "south", approved_at=TODAY)

    recomputed = catalog.recompute_report(YESTERDAY)
    assert recomputed.receipt_id != catalog.open_report(YESTERDAY).receipt_id
    assert recomputed.entry_for(R).region == "south"
    # Same historical generation, re-attributed.
    assert recomputed.entry_for(R).generation == "g1"

    # The original report remains East and independently verifiable.
    assert catalog.open_report(YESTERDAY).entry_for(R).region == "east"
    assert catalog.verify_report(YESTERDAY)


def test_every_result_opens_confirmed_version_and_metadata():
    catalog = make_catalog()
    east_meta, _ = seed_history(catalog)
    catalog.publish_report(YESTERDAY)

    # Open the exact bytes and metadata record behind the frozen report line.
    assert catalog.open_report_body(YESTERDAY, R) == b"generation-one-body"
    metadata = catalog.open_report_metadata(YESTERDAY, R)
    assert metadata.metadata_id == east_meta
    assert metadata.region == "east"
    assert metadata.generation == "g1"

    # A specific generation can also be opened directly through its receipt.
    assert catalog.open_version(R, "g1") == b"generation-one-body"
    receipt = catalog.version_receipt(R, "g1")
    assert receipt.region == "east"


def test_identical_generation_bodies_share_one_blob_but_keep_separate_receipts():
    catalog = make_catalog()
    shared_body = b"byte-identical-payload"

    g1_meta = catalog.register_metadata(R, "g1", "east", approved_at=YESTERDAY)
    catalog.present_object(
        YESTERDAY, R, "g1", shared_body, metadata_id=g1_meta
    )
    g2_meta = catalog.register_metadata(R, "g2", "west", approved_at=TODAY)
    catalog.present_object(TODAY, R, "g2", shared_body, metadata_id=g2_meta)
    catalog.publish_report(YESTERDAY)

    g1_digest = catalog.version_receipt(R, "g1").body_digest
    g2_digest = catalog.version_receipt(R, "g2").body_digest
    assert g1_digest == g2_digest
    # Only one physical blob is stored for the identical payloads.
    assert len(catalog.blob_store) == 1

    # The three queries and per-version receipts remain independently auditable.
    assert [v.generation for v in catalog.list_catalog(TODAY)] == ["g2"]
    assert catalog.open_report(YESTERDAY).entry_for(R).region == "east"
    catalog.register_metadata(R, "g1", "south", approved_at=TODAY)
    assert catalog.recompute_report(YESTERDAY).entry_for(R).region == "south"
    assert catalog.open_version(R, "g1") == shared_body
    assert catalog.open_version(R, "g2") == shared_body
    assert catalog.version_receipt(R, "g1").generation == "g1"
    assert catalog.version_receipt(R, "g2").generation == "g2"


def test_content_addressed_store_deduplicates_and_verifies():
    store = ContentAddressedStore()
    digest_one = store.put(b"same")
    digest_two = store.put(b"same")
    assert digest_one == digest_two
    assert len(store) == 1
    assert store.get(digest_one) == b"same"
    assert store.contains(digest_one)
    with pytest.raises(CatalogError):
        store.get("missing-digest")


def test_recompute_before_any_catalog_day_raises():
    catalog = make_catalog()
    with pytest.raises(CatalogError):
        catalog.recompute_report(date(2026, 1, 1))


def test_full_two_day_narrative_in_narrative_order():
    catalog = make_catalog()

    # Yesterday: g1 at path R is published under the East attribution.
    catalog.register_metadata(R, "g1", "east", approved_at=YESTERDAY)
    catalog.present_object(YESTERDAY, R, "g1", b"g1-payload")
    catalog.ingest_notification(
        "ntf-1",
        R,
        "g1",
        b"g1-payload",
        received_at=datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc),
    )
    frozen = catalog.publish_report(YESTERDAY)

    # Today: g2 from West is the current object at the same path R.
    catalog.register_metadata(R, "g2", "west", approved_at=TODAY)
    catalog.present_object(TODAY, R, "g2", b"g2-payload")

    # Today also brings the South correction for g1 and a re-delivery of the
    # original g1 notification.
    catalog.register_metadata(
        R, "g1", "south", approved_at=TODAY, source="correction"
    )
    redelivery = catalog.ingest_notification(
        "ntf-1",
        R,
        "g1",
        b"g1-payload",
        received_at=datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc),
    )

    # Query 1: today's directory shows only g2/West.
    today_view = {v.path: (v.generation, v.region) for v in catalog.list_catalog(TODAY)}
    assert today_view == {R: ("g2", "west")}

    # Query 2: yesterday's frozen report reopens as East.
    reopened = catalog.open_report(YESTERDAY)
    assert reopened.receipt_id == frozen.receipt_id
    assert reopened.entry_for(R).region == "east"
    assert catalog.open_report_body(YESTERDAY, R) == b"g1-payload"
    assert catalog.open_report_metadata(YESTERDAY, R).region == "east"

    # Query 3: recomputing yesterday with newest evidence yields South.
    recomputed = catalog.recompute_report(YESTERDAY)
    assert recomputed.entry_for(R).region == "south"
    assert recomputed.entry_for(R).generation == "g1"
    assert recomputed.receipt_id != frozen.receipt_id

    # The old notification left a reception trace but no directory entry.
    assert redelivery.duplicate_of is not None
    assert len(catalog.notification_trace(notification_id="ntf-1")) == 2
    assert [v.generation for v in catalog.list_catalog(TODAY)] == ["g2"]

    # Both frozen and recomputed results are independently verifiable.
    assert catalog.verify_report(YESTERDAY)


def test_metadata_lookup_respects_as_of_effective_date():
    catalog = make_catalog()
    catalog.register_metadata(R, "g1", "east", approved_at=YESTERDAY)
    catalog.register_metadata(R, "g1", "south", approved_at=TODAY)

    assert catalog.metadata_for(R, "g1", as_of=YESTERDAY).region == "east"
    assert catalog.metadata_for(R, "g1", as_of=TODAY).region == "south"
    assert catalog.metadata_for(R, "g1").region == "south"
    with pytest.raises(CatalogError):
        catalog.metadata_for(R, "g1", as_of=date(2026, 1, 1))
