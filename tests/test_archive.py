from __future__ import annotations

import pathlib

import feedparser.archive

FIXTURES = pathlib.Path(__file__).parent / "archive"

SUPPLIER = "supplier.example"
SUPPLIER_KEY = b"supplier-signing-key"


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def identity_receipt() -> dict:
    return feedparser.archive.sign_receipt(
        {
            "supplier": SUPPLIER,
            "receipt_id": "id-a-1",
            "kind": "identity",
            "payload": {
                "assertion_id": "id-a",
                "work_id": "A",
                "members": [
                    {"source": "rss", "id": "r1"},
                    {"source": "atom", "id": "a1"},
                ],
            },
        },
        SUPPLIER_KEY,
    )


def retraction_receipt() -> dict:
    return feedparser.archive.sign_receipt(
        {
            "supplier": SUPPLIER,
            "receipt_id": "ret-a-1",
            "kind": "retraction",
            "payload": {
                "work_id": "A",
                "event_id": "retract-a-generation-1",
                "reason": "withdrawn by supplier",
                "target": {
                    "generation": 1,
                    "revision": 1,
                    "published": "2026-11-01T09:00:00+00:00",
                },
            },
        },
        SUPPLIER_KEY,
    )


def publication_receipt() -> dict:
    return feedparser.archive.sign_receipt(
        {
            "supplier": SUPPLIER,
            "receipt_id": "pub-a-2",
            "kind": "publication",
            "payload": {
                "publication_id": "pub-a-generation-2",
                "work_id": "A",
                "source": "rss",
                "id": "r3",
                "generation": 2,
                "revision": 3,
                "published": "2026-12-01T12:00:00+00:00",
                "link": "https://example.org/articles/shared",
                "supersedes_retraction": "retract-a-generation-1",
                "title": "A: republished",
            },
        },
        SUPPLIER_KEY,
    )


def identity_rss_only() -> dict:
    return feedparser.archive.sign_receipt(
        {
            "supplier": SUPPLIER,
            "receipt_id": "id-a-rss",
            "kind": "identity",
            "payload": {
                "assertion_id": "id-a-rss",
                "work_id": "A",
                "members": [{"source": "rss", "id": "r1"}],
            },
        },
        SUPPLIER_KEY,
    )


def new_archive() -> feedparser.archive.Archive:
    return feedparser.archive.Archive({SUPPLIER: SUPPLIER_KEY})


def ingest_base(archive: feedparser.archive.Archive) -> None:
    archive.record_feed(
        fixture("feed-a-rss-initial.xml"), origin="https://example.org/feed/rss"
    )
    archive.record_feed(
        fixture("feed-a-atom-initial.xml"), origin="https://example.org/feed/atom"
    )
    archive.record_feed(
        fixture("feed-a-rss-correction.xml"), origin="https://example.org/feed/rss"
    )
    archive.record_feed(
        fixture("feed-a-atom-correction.xml"), origin="https://example.org/feed/atom"
    )
    archive.record_feed(
        fixture("feed-b-rss.xml"), origin="https://example.org/feed/rss"
    )
    archive.record_feed(
        fixture("feed-b-atom.xml"), origin="https://example.org/feed/atom"
    )


def confirmations(archive: feedparser.archive.Archive) -> list[tuple]:
    snapshot = archive.snapshot()
    return sorted(
        (
            item["work_id"],
            item["generation"],
            item["revision"],
            item["content_digest"],
            item["status"],
        )
        for item in snapshot["revisions"]
    )


def test_current_entry_and_full_history_after_signed_identity():
    archive = new_archive()
    ingest_base(archive)
    assert archive.record_receipt(identity_receipt()) is True

    snapshot = archive.snapshot()
    current = {item["work_id"]: item for item in snapshot["current"]}
    assert set(current) == {"A", "source:rss:b1", "source:atom:b2"}
    assert current["A"]["generation"] == 1
    assert current["A"]["revision"] == 2

    work = archive.open("A")
    assert [(item["revision"], item["status"]) for item in work["revisions"]] == [
        (1, "historic"),
        (2, "current"),
    ]

    for revision in work["revisions"]:
        sources = {
            (source["source"], source["source_id"])
            for source in revision["sources"]
        }
        assert sources == {("rss", "r1"), ("atom", "a1")}

    assert work["revisions"][0]["published"] == "2026-11-01T09:00:00+00:00"
    assert work["revisions"][1]["published"] == "2026-11-02T10:00:00+00:00"


def test_same_link_without_crosswalk_stays_separate():
    archive = new_archive()
    ingest_base(archive)
    assert archive.record_receipt(identity_receipt()) is True

    a = archive.open("A")
    b_rss = archive.open_source("rss", "b1")
    b_atom = archive.open_source("atom", "b2")

    assert a["work_id"] == "A"
    assert b_rss["work_id"] == "source:rss:b1"
    assert b_atom["work_id"] == "source:atom:b2"
    assert all(revision["work_id"] != "A" for revision in b_rss["revisions"])
    assert all(revision["work_id"] != "A" for revision in b_atom["revisions"])
    for work in (a, b_rss, b_atom):
        assert work["current"]["link"] == "https://example.org/articles/shared"

    unresolved = archive.snapshot()["unresolved"]
    assert any(
        item["reason"] == "no_signed_identity"
        and item["work_id"] == "source:rss:b1"
        for item in unresolved
    )
    assert any(
        item["reason"] == "no_signed_identity"
        and item["work_id"] == "source:atom:b2"
        for item in unresolved
    )


def test_retraction_applies_to_old_generation_and_republished_generation_wins():
    archive = new_archive()
    ingest_base(archive)
    assert archive.record_receipt(identity_receipt()) is True
    assert archive.record_receipt(retraction_receipt()) is True
    archive.record_feed(
        fixture("feed-a-republished.xml"), origin="https://example.org/feed/rss"
    )
    assert archive.record_receipt(publication_receipt()) is True

    work = archive.open("A")
    statuses = {
        (revision["generation"], revision["revision"]): revision["status"]
        for revision in work["revisions"]
    }
    assert statuses[(1, 1)] == "retracted"
    assert statuses[(1, 2)] == "withdrawn"
    assert statuses[(2, 3)] == "current"
    assert work["state"] == "active"

    retraction = work["retractions"][0]
    assert retraction["event_id"] == "retract-a-generation-1"
    assert retraction["target"] == {
        "generation": 1,
        "revision": 1,
        "published": "2026-11-01T09:00:00+00:00",
    }
    assert retraction["status"] == "superseded"
    assert retraction["superseded_by"] == ["publication:pub-a-generation-2"]

    snapshot = archive.snapshot()
    assert [item["work_id"] for item in snapshot["current"]].count("A") == 1
    current_a = next(item for item in snapshot["current"] if item["work_id"] == "A")
    assert current_a["generation"] == 2
    assert current_a["revision"] == 3


def test_late_duplicate_retraction_is_one_event_and_cannot_withdraw_new_version():
    archive = new_archive()
    ingest_base(archive)
    assert archive.record_receipt(identity_receipt()) is True
    assert archive.record_receipt(retraction_receipt()) is True
    archive.record_feed(
        fixture("feed-a-republished.xml"), origin="https://example.org/feed/rss"
    )
    assert archive.record_receipt(publication_receipt()) is True

    duplicate = dict(retraction_receipt())
    duplicate["receipt_id"] = "ret-a-late-delivery"
    signed_duplicate = feedparser.archive.sign_receipt(duplicate, SUPPLIER_KEY)
    assert archive.record_receipt(signed_duplicate) is True

    snapshot = archive.snapshot()
    assert len(snapshot["retractions"]) == 1
    assert snapshot["retractions"][0]["receipt_ids"] == [
        "ret-a-1",
        "ret-a-late-delivery",
    ]
    current_a = next(item for item in snapshot["current"] if item["work_id"] == "A")
    assert (current_a["generation"], current_a["revision"]) == (2, 3)
    assert archive.open("A")["state"] == "active"


def test_atom_arrives_before_crosswalk_then_merges_but_b_remains_separate():
    archive = new_archive()
    archive.record_feed(
        fixture("feed-a-atom-initial.xml"), origin="https://example.org/feed/atom"
    )
    archive.record_feed(
        fixture("feed-b-atom.xml"), origin="https://example.org/feed/atom"
    )

    snapshot = archive.snapshot()
    assert {item["work_id"] for item in snapshot["current"]} == {
        "source:atom:a1",
        "source:atom:b2",
    }
    assert all(
        item["reason"] == "no_signed_identity"
        for item in snapshot["unresolved"]
        if item["kind"] == "work"
    )

    assert archive.record_receipt(identity_rss_only()) is True
    archive.record_feed(
        fixture("feed-a-rss-initial.xml"), origin="https://example.org/feed/rss"
    )
    assert archive.record_receipt(identity_receipt()) is True

    # The pending Atom item is merged into A by signed identity.
    assert archive.open_source("atom", "a1")["work_id"] == "A"
    a = archive.open("A")
    assert a["current"]["revision"] == 1
    assert {
        (source["source"], source["id"]) for source in a["current"]["source_ids"]
    } == {
        ("rss", "r1"),
        ("atom", "a1"),
    }

    b = archive.open_source("atom", "b2")
    assert b["work_id"] == "source:atom:b2"
    assert b["current"]["revision"] == 1
    assert archive.open("A")["work_id"] != b["work_id"]


def test_bad_signature_is_evidence_insufficient_and_does_not_merge():
    archive = new_archive()
    ingest_base(archive)
    forged = dict(identity_receipt())
    forged["payload"] = {
        "assertion_id": "id-a-forged",
        "work_id": "A",
        "members": [
            {"source": "rss", "id": "r1"},
            {"source": "atom", "id": "a1"},
            {"source": "rss", "id": "b1"},
        ],
    }
    assert archive.record_receipt(forged) is False

    snapshot = archive.snapshot()
    assert any(
        item["reason"] == "bad_signature" for item in snapshot["unresolved"]
    )
    assert {item["work_id"] for item in snapshot["current"]} == {
        "source:rss:r1",
        "source:atom:a1",
        "source:rss:b1",
        "source:atom:b2",
    }


def test_missing_observation_never_retracts_anything():
    archive = new_archive()
    ingest_base(archive)
    assert archive.record_receipt(identity_receipt()) is True
    assert archive.record_receipt(retraction_receipt()) is True

    # A later response omits A.  That absence is not proof of retraction;
    # the signed retraction remains the only governing evidence.
    archive.record_feed(
        fixture("feed-b-only-rss.xml"), origin="https://example.org/feed/rss"
    )
    snapshot = archive.snapshot()
    retracted = archive.open("A")
    assert retracted["state"] == "retracted"
    assert all(
        revision["status"] in {"retracted", "withdrawn"}
        for revision in retracted["revisions"]
    )
    assert snapshot["retractions"][0]["status"] == "applied"
    assert snapshot["retractions"][0]["target"]["revision"] == 1

    # B is untouched by A's retraction.
    b = archive.open_source("rss", "b1")
    assert b["state"] == "active"
    assert b["revisions"][0]["status"] == "current"
    assert b["retractions"] == []


def test_replay_is_order_equivalent_for_two_ingestion_orders():
    stop = dict(retraction_receipt())
    stop["receipt_id"] = "ret-a-early"
    signed_stop = feedparser.archive.sign_receipt(stop, SUPPLIER_KEY)

    forward = new_archive()
    forward.record_feed(
        fixture("feed-a-rss-initial.xml"), origin="https://example.org/feed/rss"
    )
    forward.record_feed(
        fixture("feed-a-rss-correction.xml"), origin="https://example.org/feed/rss"
    )
    forward.record_receipt(identity_receipt())
    forward.record_receipt(signed_stop)
    forward_log = forward.log()

    backward = new_archive()
    backward.record_receipt(signed_stop)
    backward.record_feed(
        fixture("feed-a-rss-correction.xml"), origin="https://example.org/feed/rss"
    )
    backward.record_feed(
        fixture("feed-a-rss-initial.xml"), origin="https://example.org/feed/rss"
    )
    backward.record_receipt(identity_receipt())
    backward_log = backward.log()

    forward_replay = feedparser.archive.replay(forward_log, {SUPPLIER: SUPPLIER_KEY})
    backward_replay = feedparser.archive.replay(backward_log, {SUPPLIER: SUPPLIER_KEY})

    assert confirmations(forward_replay) == confirmations(backward_replay)
    assert forward_replay.snapshot()["retractions"] == backward_replay.snapshot()[
        "retractions"
    ]


def test_identical_replay_is_stable_and_evidence_free():
    archive = new_archive()
    ingest_base(archive)
    assert archive.record_receipt(identity_receipt()) is True
    assert archive.record_receipt(retraction_receipt()) is True
    archive.record_feed(
        fixture("feed-a-republished.xml"), origin="https://example.org/feed/rss"
    )
    assert archive.record_receipt(publication_receipt()) is True
    first = archive.snapshot()

    replayed = feedparser.archive.replay(archive.log(), {SUPPLIER: SUPPLIER_KEY})
    assert confirmations(replayed) == confirmations(archive)
    assert replayed.snapshot() == first
    assert replayed.log() == archive.log()

    # Re-recording the same raw pages and receipts must not add events.
    replayed.record_feed(
        fixture("feed-a-rss-initial.xml"), origin="https://example.org/feed/rss"
    )
    replayed.record_receipt(retraction_receipt())
    assert replayed.snapshot() == first


def test_unresolved_surfaces_missing_metadata_and_feed_errors():
    archive = new_archive()
    archive.record_feed(b"not a feed at all", origin="https://example.org/feed/bad")
    archive.record_feed(
        b"""<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>
        <item><guid isPermaLink="false">n1</guid><link>https://e/x</link>
        <description>no revision metadata</description></item></channel></rss>""",
        origin="https://example.org/feed/rss",
    )
    snapshot = archive.snapshot()
    kinds = {item["kind"] for item in snapshot["unresolved"]}
    reasons = {item["reason"] for item in snapshot["unresolved"]}
    assert "feed_parse_error" in kinds
    assert "missing_revision_metadata" in reasons
    assert snapshot["current"] == []


def test_single_feed_publish_then_retract_and_late_evidence_order():
    forward = new_archive()
    forward.record_feed(
        fixture("feed-a-atom-initial.xml"), origin="https://example.org/feed/atom"
    )
    forward.record_feed(
        fixture("feed-a-atom-correction.xml"), origin="https://example.org/feed/atom"
    )
    assert forward.record_receipt(identity_receipt()) is True
    assert forward.record_receipt(retraction_receipt()) is True

    late = new_archive()
    assert late.record_receipt(retraction_receipt()) is True

    # A retraction alone names no known work: it is pending, not proof.
    late_before = late.snapshot()
    assert late_before["current"] == []
    assert late_before["revisions"] == []
    assert late_before["retractions"][0]["status"] == "pending_identity"
    assert {
        (item["kind"], item["work_id"])
        for item in late_before["unresolved"]
    } >= {("retraction", "A")}

    # The crosswalk arrives late but the confirmed facts converge.
    assert late.record_receipt(identity_receipt()) is True
    late.record_feed(
        fixture("feed-a-atom-initial.xml"), origin="https://example.org/feed/atom"
    )
    late.record_feed(
        fixture("feed-a-atom-correction.xml"), origin="https://example.org/feed/atom"
    )

    assert confirmations(forward) == confirmations(late)
    assert forward.snapshot()["retractions"] == late.snapshot()["retractions"]
    assert forward.open("A")["state"] == "retracted"
    assert late.open("A")["state"] == "retracted"
