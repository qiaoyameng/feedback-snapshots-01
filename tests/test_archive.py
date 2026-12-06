from __future__ import annotations

import json
import warnings

import pytest

import feedparser
from feedparser.archive import (
    RoundKind,
    RowStatus,
    SubscriptionArchive,
    UpdatedProvenance,
    migrate_archive,
    read_entry_update,
)


def atom_entry(
    identity: str,
    title: str,
    published: str,
    updated: str | None = None,
    summary: str | None = None,
) -> str:
    parts = [f"<id>{identity}</id>", f"<title>{title}</title>"]
    if published:
        parts.append(f"<published>{published}</published>")
    if updated:
        parts.append(f"<updated>{updated}</updated>")
    if summary:
        parts.append(f"<summary>{summary}</summary>")
    return "<entry>" + "".join(parts) + "</entry>"


def atom_feed(*entries: str) -> str:
    return (
        '<feed xmlns="http://www.w3.org/2005/Atom">' + "".join(entries) + "</feed>"
    )


def rss_item(
    identity: str,
    title: str,
    pub_date: str | None = None,
    dc_date: str | None = None,
) -> str:
    parts = [f"<guid>{identity}</guid>", f"<title>{title}</title>"]
    if pub_date:
        parts.append(f"<pubDate>{pub_date}</pubDate>")
    if dc_date:
        parts.append(f"<dc:date>{dc_date}</dc:date>")
    return "<item>" + "".join(parts) + "</item>"


def rss_feed(*items: str) -> str:
    return (
        '<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">'
        "<channel>"
        + "".join(items)
        + "</channel></rss>"
    )


LEGACY_WATERMARK = "2024-01-10T00:00:00Z"

LEGACY_ROWS = [
    {
        "id": "a",
        "title": "Alpha",
        "link": "https://example.test/a",
        "published": "2024-01-02T00:00:00Z",
        "published_parsed": [2024, 1, 2, 0, 0, 0, 0, 0, 0],
        "updated": "2024-01-02T00:00:00Z",
        "updated_parsed": [2024, 1, 2, 0, 0, 0, 0, 0, 0],
    },
    {
        "id": "b",
        "title": "Beta",
        "link": "https://example.test/b",
        "published": "2024-01-05T00:00:00Z",
        "published_parsed": [2024, 1, 5, 0, 0, 0, 0, 0, 0],
        "updated": "2024-01-14T00:00:00Z",
        "updated_parsed": [2024, 1, 14, 0, 0, 0, 0, 0, 0],
    },
]

LEGACY_RAW_PAGES = {
    0: rss_feed(
        rss_item("a", "Alpha", pub_date="Tue, 02 Jan 2024 00:00:00 GMT")
    ),
    1: rss_feed(
        rss_item("b", "Beta", pub_date="Fri, 05 Jan 2024 00:00:00 GMT")
    ),
}


def test_native_feedparser_distinguishes_fallback_from_explicit_updated():
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        fallback = feedparser.parse(
            rss_feed(rss_item("a", "Alpha", pub_date="Tue, 02 Jan 2024 00:00:00 GMT"))
        ).entries[0]
        explicit = feedparser.parse(
            atom_feed(
                atom_entry(
                    "a",
                    "Alpha",
                    "2024-01-02T00:00:00Z",
                    "2024-01-03T00:00:00Z",
                )
            )
        ).entries[0]

        # Old consumers keep the item/attribute fallback.
        assert fallback["updated"] == fallback["published"]
        assert fallback.updated == fallback.published
        # The old `get()` fallback still works for compatibility.
        assert fallback.get("updated") == fallback["published"]
        # Explicit accessors tell the truth.
        assert fallback.get_explicit("updated") is None
        assert "updated" not in fallback
        assert explicit.get("updated") == "2024-01-03T00:00:00Z"
        assert explicit.get_explicit("updated") == "2024-01-03T00:00:00Z"
        assert "updated" in explicit

    fallback_update = read_entry_update(fallback, "s")
    explicit_update = read_entry_update(explicit, "s")
    assert fallback_update.provenance is UpdatedProvenance.PUBLISHED_FALLBACK
    assert fallback_update.updated is None
    assert explicit_update.provenance is UpdatedProvenance.EXPLICIT
    assert explicit_update.updated == "2024-01-03T00:00:00Z"


def test_legacy_rows_are_preserved_and_classified():
    archive = migrate_archive(LEGACY_ROWS, LEGACY_WATERMARK, LEGACY_RAW_PAGES)
    alpha = archive.row("a")
    beta = archive.row("b")

    assert archive.next_increment_start() is None
    assert archive.legacy_watermark.as_of == LEGACY_WATERMARK
    assert archive.legacy_watermark.distorted is True

    assert alpha is not None and beta is not None
    assert alpha.legacy == LEGACY_ROWS[0]
    assert beta.legacy == LEGACY_ROWS[1]
    assert alpha.revision_count == 1
    assert beta.revision_count == 1
    assert alpha.current_revision.reason == "legacy"
    assert len(alpha.version_evidence) == 1
    assert alpha.version_evidence[0].provenance == (
        UpdatedProvenance.PUBLISHED_FALLBACK.value
    )

    # Both legacy dates came from published fallback, but there is no
    # evidence that distinguishes them from a real update yet.
    assert beta.version_evidence[0].provenance == (
        UpdatedProvenance.PUBLISHED_FALLBACK.value
    )
    assert beta.version_evidence[0].explicit_updated is None
    assert beta.pending_review is True
    assert beta.status == RowStatus.PENDING_REVIEW.value
    assert alpha.pending_review is True
    assert alpha.pending_reason == "published_only_no_explicit_updated"
    assert beta.legacy_status == RowStatus.PENDING_REVIEW.value
    assert beta.legacy_validated is False


def test_backfill_shuffle_with_gap_only_advances_contiguous_prefix():
    archive = migrate_archive(LEGACY_ROWS, LEGACY_WATERMARK, LEGACY_RAW_PAGES)
    receipt = archive.begin_round(
        "backfill-1",
        kind=RoundKind.BACKFILL,
        started_at="2024-03-01T00:00:00Z",
        first_page=0,
        tail_page=4,
        requested_since=LEGACY_WATERMARK,
    )
    archive.ingest_raw_page(
        "backfill-1", 2, atom_feed(atom_entry("c", "Gamma", "2024-02-02T00:00:00Z")),
        fetched_at="2024-03-01T00:05:00Z",
    )
    archive.ingest_raw_page(
        "backfill-1", 0, atom_feed(atom_entry("d", "Delta", "2024-02-01T00:00:00Z")),
        fetched_at="2024-03-01T00:06:00Z",
    )
    archive.ingest_raw_page(
        "backfill-1", 1, atom_feed(atom_entry("e", "Epsilon", "2024-02-03T00:00:00Z")),
        fetched_at="2024-03-01T00:07:00Z",
    )
    # Page 3 is the gap; page 4 arrived as the actual tail.
    archive.ingest_raw_page(
        "backfill-1", 4, atom_feed(atom_entry("f", "Zeta", "2024-02-04T00:00:00Z")),
        fetched_at="2024-03-01T00:10:00Z",
    )
    receipt = archive.finish_round("backfill-1", finished_at="2024-03-01T00:11:00Z")

    assert receipt.missing_pages == [3]
    assert receipt.missing_ranges == [[3, 3]]
    assert receipt.confirmed_pages == [0, 1, 2]
    assert receipt.received_tail_page == 4
    assert receipt.coverage_complete is False
    assert receipt.watermark_after == "2024-03-01T00:05:00Z"
    assert receipt.watermark_reason == "contiguous_confirmed_prefix"
    assert archive.next_increment_start() == "2024-03-01T00:05:00Z"

    # The restarted round must still be able to see the gap.
    archive.resume_round("backfill-1", tail_page=4)
    assert archive.receipt("backfill-1").missing_ranges == [[3, 3]]


def test_backfill_round_fills_gap_and_confirms_full_coverage():
    archive = migrate_archive(LEGACY_ROWS, LEGACY_WATERMARK, LEGACY_RAW_PAGES)
    receipt = archive.begin_round(
        "backfill-0",
        kind=RoundKind.BACKFILL,
        started_at="2023-12-01T00:00:00Z",
        first_page=0,
        tail_page=1,
    )
    archive.ingest_raw_page(
        "backfill-0",
        0,
        rss_feed(rss_item("a", "Alpha", pub_date="Tue, 02 Jan 2024 00:00:00 GMT")),
    )
    archive.finish_round("backfill-0", finished_at="2023-12-01T00:01:00Z")

    # The legacy watermarks are now provably backed by explicit dates.
    alpha = archive.row("a")
    beta = archive.row("b")
    assert alpha.pending_review is True
    assert beta.pending_review is True

    receipt = archive.begin_round(
        "backfill-2",
        kind=RoundKind.BACKFILL,
        started_at="2024-03-02T00:00:00Z",
        first_page=0,
        tail_page=4,
    )
    archive.ingest_raw_page(
        "backfill-2", 0, atom_feed(atom_entry("d", "Delta", "2024-02-01T00:00:00Z"))
    )
    archive.ingest_raw_page(
        "backfill-2", 1, atom_feed(atom_entry("e", "Epsilon", "2024-02-03T00:00:00Z"))
    )
    archive.ingest_raw_page(
        "backfill-2", 2, atom_feed(atom_entry("c", "Gamma", "2024-02-02T00:00:00Z"))
    )
    archive.ingest_raw_page(
        "backfill-2", 3, atom_feed(atom_entry("g", "Eta", "2024-02-05T00:00:00Z"))
    )
    archive.ingest_raw_page(
        "backfill-2", 4, atom_feed(atom_entry("f", "Zeta", "2024-02-04T00:00:00Z"))
    )
    receipt = archive.finish_round("backfill-2", finished_at="2024-03-02T00:10:00Z")

    assert receipt.coverage_complete is True
    assert receipt.missing_ranges == []
    assert receipt.watermark_after == "2024-03-02T00:00:00Z"
    assert archive.next_increment_start() == "2024-03-02T00:00:00Z"


def test_explicit_revision_earlier_than_legacy_watermark_is_preserved():
    archive = migrate_archive(LEGACY_ROWS, LEGACY_WATERMARK, LEGACY_RAW_PAGES)
    archive.begin_round(
        "backfill-3",
        kind=RoundKind.BACKFILL,
        started_at="2024-03-03T00:00:00Z",
        first_page=0,
        tail_page=0,
    )
    archive.ingest_raw_page(
        "backfill-3",
        0,
        rss_feed(
            rss_item(
                "b",
                "Beta",
                pub_date="Fri, 05 Jan 2024 00:00:00 GMT",
            )
        ),
    )
    archive.finish_round("backfill-3", finished_at="2024-03-03T00:01:00Z")

    beta = archive.row("b")
    assert beta is not None
    assert beta.legacy == LEGACY_ROWS[1]
    assert beta.revision_count == 1
    assert beta.current_revision.reason == "legacy"
    assert beta.pending_review is True

    archive.begin_round(
        "backfill-4",
        kind=RoundKind.BACKFILL,
        started_at="2024-03-04T00:00:00Z",
        first_page=0,
        tail_page=0,
    )
    archive.ingest_raw_page(
        "backfill-4",
        0,
        atom_feed(
            atom_entry(
                "b",
                "Beta",
                "2024-01-05T00:00:00Z",
                "2024-01-06T00:00:00Z",
                summary="A real revision, declared earlier than the old watermark.",
            )
        ),
    )
    archive.finish_round("backfill-4")
    beta = archive.row("b")

    assert beta.revision_count == 2
    assert beta.current_revision.reason == "explicit_update"
    assert beta.current_revision.updated == "2024-01-06T00:00:00Z"
    assert beta.current_revision.is_explicit is True
    assert beta.updated_provenance == UpdatedProvenance.EXPLICIT.value
    assert beta.pending_review is True
    assert beta.legacy_status == RowStatus.PENDING_REVIEW.value
    assert beta.legacy == LEGACY_ROWS[1]
    assert beta.revisions[0].reason == "legacy"
    assert beta.revisions[0].updated == "2024-01-14T00:00:00Z"


def test_republished_title_does_not_create_a_revision():
    archive = SubscriptionArchive(source="s")
    archive.begin_round(
        "incremental-0",
        kind=RoundKind.INCREMENTAL,
        first_page=0,
        tail_page=0,
        started_at="2024-04-01T00:00:00Z",
    )
    raw = atom_feed(
        atom_entry(
            "x",
            "Same title",
            "2024-03-01T00:00:00Z",
            "2024-03-02T00:00:00Z",
        )
    )
    archive.ingest_raw_page("incremental-0", 0, raw)
    archive.finish_round("incremental-0")

    archive.begin_round(
        "incremental-1",
        kind=RoundKind.INCREMENTAL,
        first_page=0,
        tail_page=0,
        started_at="2024-04-02T00:00:00Z",
    )
    archive.ingest_raw_page("incremental-1", 0, raw)
    archive.finish_round("incremental-1")

    row = archive.row("x")
    assert row.revision_count == 1
    assert row.current_revision.reason == "initial"
    assert row.updated_provenance == UpdatedProvenance.EXPLICIT.value


def test_restart_recovers_confirmed_and_missing_ranges_from_disk(tmp_path):
    archive = migrate_archive(LEGACY_ROWS, LEGACY_WATERMARK, LEGACY_RAW_PAGES)
    receipt = archive.begin_round(
        "backfill-restart",
        kind=RoundKind.BACKFILL,
        started_at="2024-05-01T00:00:00Z",
        first_page=0,
        tail_page=5,
    )
    archive.ingest_raw_page(
        "backfill-restart",
        3,
        atom_feed(atom_entry("h", "Theta", "2024-04-03T00:00:00Z")),
    )
    archive.ingest_raw_page(
        "backfill-restart",
        4,
        atom_feed(atom_entry("i", "Iota", "2024-04-04T00:00:00Z")),
    )
    archive.ingest_raw_page(
        "backfill-restart",
        5,
        atom_feed(atom_entry("j", "Kappa", "2024-04-05T00:00:00Z")),
    )
    path = tmp_path / "archive.json"
    archive.save(str(path))

    # Restart: the first half never arrived, and pages 3-5 are the tail.
    reloaded = SubscriptionArchive.load(str(path))
    receipt = reloaded.receipt("backfill-restart")
    assert receipt.confirmed_pages == []
    assert receipt.missing_ranges == [[0, 2]]
    assert receipt.received_tail_page == 5
    assert receipt.watermark_after is None
    assert reloaded.next_increment_start() is None
    assert reloaded.verify_segment("backfill-restart", 3) is True

    reloaded.resume_round("backfill-restart", tail_page=5)
    reloaded.ingest_raw_page(
        "backfill-restart",
        0,
        atom_feed(atom_entry("k", "Alpha2", "2024-04-01T00:00:00Z")),
    )
    reloaded.ingest_raw_page(
        "backfill-restart",
        1,
        atom_feed(atom_entry("l", "Beta2", "2024-04-02T00:00:00Z")),
    )
    reloaded.ingest_raw_page(
        "backfill-restart",
        2,
        atom_feed(atom_entry("m", "Gamma2", "2024-04-02T12:00:00Z")),
    )
    receipt = reloaded.finish_round(
        "backfill-restart", finished_at="2024-05-01T01:00:00Z"
    )
    assert receipt.coverage_complete is True
    assert receipt.watermark_after == "2024-05-01T00:00:00Z"
    assert reloaded.next_increment_start() == "2024-05-01T00:00:00Z"


def test_views_are_immutable_and_read_only():
    archive = migrate_archive(LEGACY_ROWS, LEGACY_WATERMARK, LEGACY_RAW_PAGES)
    view = archive.issue_view("legacy-view", issued_at="2024-02-01T00:00:00Z")
    assert view.watermark is None
    assert view.row("a").updated == "2024-01-02T00:00:00Z"
    frozen = json.dumps(view.to_dict(), sort_keys=True)

    archive.begin_round(
        "incremental-view",
        kind=RoundKind.INCREMENTAL,
        started_at="2024-02-02T00:00:00Z",
        first_page=0,
        tail_page=0,
    )
    archive.ingest_raw_page(
        "incremental-view",
        0,
        atom_feed(
            atom_entry(
                "a", "Alpha", "2024-01-02T00:00:00Z", "2024-02-02T00:00:00Z"
            )
        ),
    )
    archive.finish_round("incremental-view")

    assert archive.row("a").revision_count == 2
    assert (
        json.dumps(archive.view("legacy-view").to_dict(), sort_keys=True)
        == frozen
    )
    with pytest.raises(ValueError):
        archive.issue_view("legacy-view")


def test_full_validation_sequence_old_increment_shuffled_gap_then_incremental():
    archive = migrate_archive(LEGACY_ROWS, LEGACY_WATERMARK, LEGACY_RAW_PAGES)
    assert archive.next_increment_start() is None

    backfill = archive.begin_round(
        "backfill",
        kind=RoundKind.BACKFILL,
        started_at="2024-06-01T00:00:00Z",
        first_page=0,
        tail_page=4,
        requested_since=LEGACY_WATERMARK,
    )
    order = [3, 0, 4, 2]
    for page in order:
        archive.ingest_raw_page(
            "backfill",
            page,
            atom_feed(
                atom_entry(f"p{page}", f"P{page}", f"2024-05-0{page + 1}T00:00:00Z")
            ),
            fetched_at=f"2024-06-01T00:0{page}:00Z",
        )
    assert backfill.missing_ranges == [[1, 1]]
    backfill = archive.finish_round("backfill", finished_at="2024-06-01T00:05:00Z")
    assert backfill.confirmed_pages == [0]
    assert backfill.watermark_after == "2024-06-01T00:00:00Z"

    archive.resume_round("backfill")
    archive.ingest_raw_page(
        "backfill",
        1,
        atom_feed(atom_entry("p1", "P1", "2024-05-02T00:00:00Z")),
        fetched_at="2024-06-01T00:06:00Z",
    )
    assert archive.receipt("backfill").missing_ranges == []
    backfill = archive.finish_round(
        "backfill", finished_at="2024-06-01T00:07:00Z"
    )
    assert backfill.coverage_complete is True
    assert archive.next_increment_start() == "2024-06-01T00:00:00Z"

    incremental = archive.begin_round(
        "incremental",
        kind=RoundKind.INCREMENTAL,
        started_at="2024-07-01T00:00:00Z",
        first_page=0,
        tail_page=1,
    )
    assert incremental.requested_since == "2024-06-01T00:00:00Z"
    archive.ingest_raw_page(
        "incremental",
        0,
        atom_feed(
            atom_entry(
                "p0",
                "P0",
                "2024-05-01T00:00:00Z",
                "2024-06-30T00:00:00Z",
            )
        ),
    )
    archive.ingest_raw_page(
        "incremental",
        1,
        atom_feed(atom_entry("n1", "New one", "2024-06-30T00:00:00Z")),
    )
    incremental = archive.finish_round("incremental")

    assert incremental.coverage_complete is True
    assert incremental.watermark_after == "2024-07-01T00:00:00Z"
    assert archive.next_increment_start() == "2024-07-01T00:00:00Z"
    row = archive.row("p0")
    assert row.revision_count == 2
    assert row.current_revision.updated == "2024-06-30T00:00:00Z"
    assert row.current_revision.is_explicit is True


def test_incremental_watermark_never_regresses():
    archive = SubscriptionArchive(source="s")
    archive.begin_round(
        "inc-a",
        kind=RoundKind.INCREMENTAL,
        started_at="2024-08-02T00:00:00Z",
        first_page=0,
        tail_page=1,
    )
    archive.ingest_raw_page(
        "inc-a",
        0,
        atom_feed(atom_entry("a", "A", "2024-08-01T00:00:00Z")),
        fetched_at="2024-08-02T00:01:00Z",
    )
    archive.ingest_raw_page(
        "inc-a",
        1,
        atom_feed(atom_entry("b", "B", "2024-08-01T01:00:00Z")),
        fetched_at="2024-08-02T00:02:00Z",
    )
    archive.finish_round("inc-a")
    assert archive.next_increment_start() == "2024-08-02T00:00:00Z"

    archive.begin_round(
        "inc-b",
        kind=RoundKind.INCREMENTAL,
        started_at="2024-08-01T00:00:00Z",
        first_page=0,
        tail_page=0,
    )
    archive.ingest_raw_page(
        "inc-b",
        0,
        atom_feed(atom_entry("c", "C", "2024-07-31T00:00:00Z")),
        fetched_at="2024-08-01T00:01:00Z",
    )
    receipt = archive.finish_round("inc-b")
    assert receipt.watermark_reason == "increment_would_regress"
    assert receipt.watermark_after == "2024-08-02T00:00:00Z"
    assert archive.next_increment_start() == "2024-08-02T00:00:00Z"


def test_published_only_row_gains_explicit_update_and_keeps_revision():
    archive = migrate_archive(LEGACY_ROWS, LEGACY_WATERMARK, LEGACY_RAW_PAGES)
    alpha = archive.row("a")
    assert alpha.pending_reason == "published_only_no_explicit_updated"

    archive.begin_round(
        "late-explicit",
        kind=RoundKind.BACKFILL,
        started_at="2024-09-01T00:00:00Z",
        first_page=0,
        tail_page=0,
    )
    archive.ingest_raw_page(
        "late-explicit",
        0,
        atom_feed(
            atom_entry(
                "a",
                "Alpha",
                "2024-01-02T00:00:00Z",
                "2023-12-20T00:00:00Z",
                summary="First explicit update, earlier than the old watermark.",
            )
        ),
    )
    archive.finish_round("late-explicit")

    alpha = archive.row("a")
    assert alpha.legacy == LEGACY_ROWS[0]
    assert alpha.revision_count == 2
    assert alpha.revisions[0].reason == "legacy"
    assert alpha.revisions[0].updated == "2024-01-02T00:00:00Z"
    assert alpha.current_revision.reason == "explicit_update"
    assert alpha.current_revision.updated == "2023-12-20T00:00:00Z"
    assert alpha.pending_review is True
    assert alpha.legacy_status == RowStatus.PENDING_REVIEW.value
