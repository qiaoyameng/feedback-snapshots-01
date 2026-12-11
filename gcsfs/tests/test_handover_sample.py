"""Offline checks for the generation-pinned archive handover sample."""

import pytest

from gcsfs.tests.handover_sample import (
    GenerationUnavailable,
    Handover,
    build_sample,
    format_report,
    run_sample,
)


@pytest.fixture
def report(tmp_path):
    return run_sample(tmp_path)


def _reads(report, name, purpose=None):
    return [
        r
        for r in report["reads"]
        if r["object"].endswith("/" + name)
        and (purpose is None or r["purpose"] == purpose)
    ]


def test_a1_resumes_only_the_missing_half(report):
    a1 = report["after"]["A1"]
    assert a1["generation"] == 7
    assert a1["product_bytes"] == 8192
    assert a1["committed_bytes"] == 8192
    assert a1["status"] == "settled"
    assert a1["missing_ranges"] == []
    assert a1["product_sha256"] is not None

    # The landed half is re-read only to verify it; the gap is fetched once.
    assert [
        (r["range"], r["outcome"], r["generation"]) for r in _reads(report, "A1")
    ] == [
        ([0, 4096], "ok", 7),
        ([4096, 8192], "ok", 7),
    ]


def test_a1_product_matches_generation_7(tmp_path):
    source, handover = build_sample(tmp_path)
    handover.settle(handover.load("A1"))
    product = (tmp_path / "A1.part").read_bytes()
    assert product == source.read("A", "A1", 7, purpose="test-compare")


def test_b1_keeps_prefix_and_marks_generation_3_missing(report):
    b1 = report["after"]["B1"]
    assert b1["generation"] == 3
    assert b1["product_bytes"] == 1024
    assert b1["committed_bytes"] == 1024
    assert b1["status"] == "pending-generation-missing"
    assert b1["missing_ranges"] == [[1024, 1920]]
    assert b1["product_sha256"] is None

    # The pinned read fails; it is not silently retried without the generation.
    assert [
        (r["range"], r["outcome"], r["generation"])
        for r in _reads(report, "B1")
        if r["purpose"] != "daily-current"
    ] == [
        ([0, 1024], "generation-unavailable", 3),
        ([1024, 1920], "generation-unavailable", 3),
    ]


def test_b_listing_coverage_is_still_unsettled(report):
    unknown = report["after"]["B1"]["unknown_coverage"]
    assert unknown == [
        "B/page-after-page-2",
        "B/B2: body not held",
    ]
    assert report["reopen"]["B1"]["unknown_coverage"] == unknown


def test_generation_4_is_daily_current_only(report):
    daily = report["after"]["daily_current"]
    assert daily["generation"] == 4
    assert daily["bytes"] == 3072
    assert daily["settled_into_old_batch"] is False

    # The old receipt still describes generation 3 and 1024 landed bytes; the
    # 3072-byte generation-4 body never appears in its product or commitment.
    assert report["after"]["B1"]["generation"] == 3
    assert report["after"]["B1"]["committed_bytes"] == 1024
    assert report["after"]["B1"]["product_bytes"] == 1024

    assert [(r["purpose"], r["generation"]) for r in _reads(report, "B1")] == [
        ("verify-product", 3),
        ("daily-current", 4),
        ("resume", 3),
    ]


def test_reopen_finds_one_product_and_does_not_rebill_a1(report):
    assert report["after"]["products"] == ["A1.part", "B1.part"]
    assert report["reopen"]["A1"]["status"] == "settled"
    assert report["reopen"]["A1_reads"] == 0
    assert report["reopen"]["A1_resume_reads"] == 0
    assert report["reopen"]["B1"]["status"] == "pending-generation-missing"
    assert report["reopen"]["B1"]["missing_ranges"] == [[1024, 1920]]


def test_product_ahead_of_receipt_is_recovered_not_refetched(tmp_path):
    source = build_sample(tmp_path)[0]
    handover = Handover(source, tmp_path)
    receipt = handover.claim(
        "A",
        "A1",
        7,
        8192,
        prefix=source.read("A", "A1", 7, 0, 4096, purpose="seed"),
        listed_objects=["A1"],
        next_page_token=None,
    )
    # Land another block without writing the receipt, as the reported
    # interruption did.
    with open(receipt.path, "ab") as f:
        f.write(source.read("A", "A1", 7, 4096, 8192, purpose="crash-write"))
    assert receipt.path.stat().st_size == 8192
    assert handover.load("A1").committed_bytes == 0

    reads_before = len(source.reads)
    settled = handover.settle(handover.load("A1"))
    resume_reads = [
        r for r in source.reads[reads_before:] if r.purpose == "resume"
    ]

    assert settled.status == "settled"
    assert settled.committed_bytes == 8192
    assert resume_reads == []


def test_settle_refuses_to_mix_an_unpinned_read(tmp_path):
    source = build_sample(tmp_path)[0]
    handover = Handover(source, tmp_path)
    handover.claim("A", "A1", 7, 8192)

    # A normal live read is a different purpose and cannot be mistaken for
    # pinned claim progress.
    daily = handover.daily_current_read("A", "A1")
    assert len(daily) == 8192
    assert handover.load("A1").committed_bytes == 0

    # B1's pinned generation 3 is gone even though generation 4 is readable.
    assert len(handover.daily_current_read("B", "B1")) == 3072
    with pytest.raises(GenerationUnavailable):
        source.read("B", "B1", 3, purpose="resume")


def test_report_text_is_stable(report):
    text = format_report(report)
    assert "A1: gen=7 product=8192B committed=8192B status=settled" in text
    assert (
        "B1: gen=3 product=1024B committed=1024B "
        "status=pending-generation-missing" in text
    )
    assert "daily B/B1: gen=4 bytes=3072 settled_into_old_batch=False" in text
