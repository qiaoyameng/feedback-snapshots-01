"""Tests for the local night-directory catalog ingestion entry point."""

from __future__ import annotations

import json

import pytest

from parsel.catalog_ingest import (
    CatalogIngest,
    CatalogParseError,
    Format,
    PartitionStatus,
    ReceiptStatus,
    RepresentationRef,
    detect_format,
    parse_catalog,
)

SOURCE_URL = "https://supplier.example/night/catalog"
OTHER_URL = "https://mirror.example/night/catalog"


def json_catalog(issue, ready, partitions, catalog):
    return json.dumps(
        {
            "issue": issue,
            "ready": ready,
            "partitions": list(partitions),
            "catalog": catalog,
        },
        ensure_ascii=False,
    )


def json_entry(partition, version, ready, members=()):
    return {
        "partition": partition,
        "version": version,
        "ready": ready,
        "members": list(members),
    }


def html_catalog(issue, ready, partitions, sections):
    list_items = "".join(
        f'<li data-partition="{name}">{name}</li>' for name in partitions
    )
    section_html = "".join(
        '<section class="partition" '
        f'data-partition="{section["partition"]}" '
        f'data-version="{section["version"]}" '
        f'data-ready="{str(section["ready"]).lower()}">'
        '<ul class="members">'
        + "".join(
            f'<li class="member" data-member="{member}"></li>'
            for member in section["members"]
        )
        + "</ul></section>"
        for section in sections
    )
    return (
        f'<article class="catalog" data-issue="{issue}" '
        f'data-ready="{str(ready).lower()}">'
        f'<ol class="partition-list">{list_items}</ol>'
        f"{section_html}</article>"
    )


def html_entry(partition, version, ready, members=()):
    return {
        "partition": partition,
        "version": version,
        "ready": ready,
        "members": list(members),
    }


def partition_snapshot(ingest, issue, partition):
    snapshot = ingest.snapshot(issue)
    matches = [part for part in snapshot.partitions if part.partition == partition]
    assert len(matches) == 1
    return matches[0]


def test_parse_json_reads_issue_manifest_ready_and_partitions():
    payload = json_catalog(
        "10",
        False,
        ["east", "west"],
        [json_entry("east", 2, True, ["e1", "e2"])],
    )

    parsed = parse_catalog(payload, SOURCE_URL)

    assert parsed.issue == "10"
    assert parsed.manifest == ("east", "west")
    assert parsed.ready is False
    assert parsed.format is Format.JSON
    declaration = parsed.declarations[0]
    assert declaration.partition == "east"
    assert declaration.version == 2
    assert declaration.ready is True
    assert declaration.members == ("e1", "e2")
    assert declaration.source_url == SOURCE_URL


def test_parse_html_reads_issue_manifest_ready_and_partitions():
    payload = html_catalog(
        "10",
        True,
        ["east", "west"],
        [html_entry("west", 2, True, [])],
    )

    parsed = parse_catalog(payload, SOURCE_URL)

    assert parsed.issue == "10"
    assert parsed.manifest == ("east", "west")
    assert parsed.ready is True
    assert parsed.format is Format.HTML
    declaration = parsed.declarations[0]
    assert declaration.partition == "west"
    assert declaration.version == 2
    assert declaration.ready is True
    assert declaration.members == ()
    assert declaration.source_url == SOURCE_URL


def test_detect_format_uses_content_type_then_body():
    assert detect_format("{}", "application/json; charset=utf-8") is Format.JSON
    assert detect_format("<article></article>", "text/html") is Format.HTML
    assert detect_format('{"issue": "10"}') is Format.JSON
    assert detect_format("  <article></article>") is Format.HTML


def test_malformed_json_is_rejected_not_treated_as_ready():
    ingest = CatalogIngest()

    result = ingest.receive("{not json", SOURCE_URL, "application/json")

    assert result.receipt.status is ReceiptStatus.REJECTED
    assert result.parsed is None
    assert ingest.publication is None
    assert isinstance(result.receipt.detail, str)


def test_html_without_catalog_root_is_rejected():
    ingest = CatalogIngest()

    result = ingest.receive("<html><body>maintenance</body></html>", SOURCE_URL)

    assert result.receipt.status is ReceiptStatus.REJECTED
    assert ingest.publication is None


def test_missing_issue_identifier_is_rejected():
    payload = json.dumps({"ready": True, "partitions": ["east"], "catalog": []})
    with pytest.raises(CatalogParseError, match="no issue identifier"):
        parse_catalog(payload, SOURCE_URL)


def test_empty_parse_result_does_not_prove_readiness():
    ingest = CatalogIngest()
    payload = json_catalog("10", False, ["east", "west"], [])

    result = ingest.receive(payload, SOURCE_URL)
    snapshot = ingest.snapshot("10")

    assert result.receipt.status is ReceiptStatus.IGNORED
    assert snapshot.ready is False
    assert snapshot.complete is False
    assert snapshot.candidate is None
    assert ingest.publication is None
    for part in snapshot.partitions:
        assert part.status is PartitionStatus.PENDING


def test_preparing_partition_is_ignored_even_without_members():
    ingest = CatalogIngest()
    ingest.receive(
        json_catalog("10", False, ["east"], [json_entry("east", 2, False)]),
        SOURCE_URL,
    )

    part = partition_snapshot(ingest, "10", "east")
    assert part.status is PartitionStatus.PENDING
    assert part.version is None
    assert ingest.publication is None


def test_ready_empty_partition_is_accepted_and_published():
    ingest = CatalogIngest()

    result = ingest.receive(
        html_catalog("10", True, ["west"], [html_entry("west", 2, True, [])]),
        SOURCE_URL,
    )

    assert result.receipt.status is ReceiptStatus.ACCEPTED
    assert result.published is not None
    assert result.published.issue == "10"
    published_partition = result.published.partitions[0]
    assert published_partition.partition == "west"
    assert published_partition.members == ()
    assert published_partition.representations == (
        RepresentationRef(format=Format.HTML, source_url=SOURCE_URL),
    )


def test_full_nightly_replay_with_stepwise_evidence():
    ingest = CatalogIngest()

    old_html = html_catalog(
        "9",
        True,
        ["east", "west"],
        [
            html_entry("east", 1, True, ["old-east"]),
            html_entry("west", 1, True, ["old-west"]),
        ],
    )
    first = ingest.receive(old_html, SOURCE_URL)
    assert first.receipt.status is ReceiptStatus.ACCEPTED
    assert first.published is not None
    assert first.published.issue == "9"
    assert ingest.publication.issue == "9"
    for partition in ("east", "west"):
        evidence = ingest.evidence("9", partition)
        assert len(evidence) == 1
        assert evidence[0].format is Format.HTML
        assert evidence[0].source_url == SOURCE_URL

    next_json = json_catalog(
        "10",
        False,
        ["east", "west"],
        [json_entry("east", 2, True, ["new-east"])],
    )
    second = ingest.receive(next_json, SOURCE_URL)
    assert second.receipt.status is ReceiptStatus.ACCEPTED
    assert second.published is None
    candidate = ingest.snapshot("10")
    assert candidate.complete is False
    assert candidate.candidate is None
    assert ingest.publication.issue == "9"
    east = partition_snapshot(ingest, "10", "east")
    west = partition_snapshot(ingest, "10", "west")
    assert east.status is PartitionStatus.READY
    assert east.formats == (Format.JSON,)
    assert west.status is PartitionStatus.PENDING

    preparing = json_catalog(
        "10",
        False,
        ["east", "west"],
        [json_entry("west", 2, False, [])],
    )
    third = ingest.receive(preparing, SOURCE_URL)
    assert third.receipt.status is ReceiptStatus.IGNORED
    assert partition_snapshot(ingest, "10", "west").status is PartitionStatus.PENDING
    assert partition_snapshot(ingest, "10", "east").status is PartitionStatus.READY
    assert ingest.publication.issue == "9"

    empty_west_html = html_catalog(
        "10",
        True,
        ["east", "west"],
        [html_entry("west", 2, True, [])],
    )
    fourth = ingest.receive(empty_west_html, SOURCE_URL)
    assert fourth.receipt.status is ReceiptStatus.ACCEPTED
    assert fourth.published is not None
    assert fourth.published.issue == "10"
    assert ingest.publication.issue == "10"
    published = {part.partition: part for part in ingest.publication.partitions}
    assert published["east"].version == 2
    assert published["east"].members == ("new-east",)
    assert published["east"].representations[0].format is Format.JSON
    assert published["west"].version == 2
    assert published["west"].members == ()
    assert published["west"].representations[0].format is Format.HTML
    for part in ingest.publication.partitions:
        assert all(ref.source_url == SOURCE_URL for ref in part.representations)

    late_old = ingest.receive(old_html, SOURCE_URL)
    assert late_old.receipt.status is ReceiptStatus.DUPLICATE
    assert late_old.published is None
    assert ingest.publication.issue == "10"
    assert ingest.evidence("9", "east")[0].payload == old_html

    late_preparing = ingest.receive(preparing, SOURCE_URL)
    assert late_preparing.receipt.status is ReceiptStatus.DUPLICATE
    assert ingest.publication.issue == "10"
    assert partition_snapshot(ingest, "10", "west").status is PartitionStatus.READY


def test_late_preparing_response_does_not_revoke_ready_partition():
    ingest = CatalogIngest()
    ready = json_catalog("10", True, ["east"], [json_entry("east", 2, True, ["a"])])
    ingest.receive(ready, SOURCE_URL)
    preparing = json_catalog("10", False, ["east"], [json_entry("east", 2, False)])

    result = ingest.receive(preparing, SOURCE_URL)

    assert result.receipt.status is ReceiptStatus.IGNORED
    assert partition_snapshot(ingest, "10", "east").status is PartitionStatus.READY
    assert ingest.publication.issue == "10"


def test_conflicting_member_scopes_quarantine_only_partition():
    ingest = CatalogIngest()
    ingest.receive(
        json_catalog(
            "10",
            True,
            ["east", "west"],
            [json_entry("east", 2, True, ["a"])],
        ),
        SOURCE_URL,
    )

    conflict = ingest.receive(
        html_catalog(
            "10",
            True,
            ["east", "west"],
            [html_entry("east", 2, True, ["b"])],
        ),
        SOURCE_URL,
    )

    assert conflict.receipt.status is ReceiptStatus.CONFLICT
    assert conflict.receipt.conflicts == ("east",)
    assert ingest.publication is None
    east = partition_snapshot(ingest, "10", "east")
    assert east.status is PartitionStatus.CONFLICT
    retained = ingest.conflict_evidence("10", "east")
    assert {decl.format for decl in retained} == {Format.JSON, Format.HTML}
    assert {decl.members for decl in retained} == {("a",), ("b",)}
    assert all(decl.source_url == SOURCE_URL for decl in retained)

    west_ready = ingest.receive(
        html_catalog(
            "10",
            True,
            ["east", "west"],
            [html_entry("west", 2, True, ["w"])],
        ),
        SOURCE_URL,
    )
    assert west_ready.receipt.status is ReceiptStatus.ACCEPTED
    assert west_ready.published is None
    assert ingest.snapshot("10").complete is False
    assert partition_snapshot(ingest, "10", "west").status is PartitionStatus.READY
    assert partition_snapshot(ingest, "10", "east").status is PartitionStatus.CONFLICT


def test_conflict_after_publication_keeps_old_catalog_until_correction():
    ingest = CatalogIngest()
    ingest.receive(
        json_catalog(
            "10",
            True,
            ["east", "west"],
            [json_entry("east", 2, True, ["a"])],
        ),
        SOURCE_URL,
    )
    ingest.receive(
        html_catalog(
            "10",
            True,
            ["east", "west"],
            [html_entry("west", 2, True, ["w"])],
        ),
        SOURCE_URL,
    )
    assert ingest.publication.issue == "10"

    ingest.receive(
        html_catalog(
            "10",
            True,
            ["east", "west"],
            [html_entry("east", 2, True, ["b"])],
        ),
        SOURCE_URL,
    )

    assert ingest.snapshot("10").candidate is None
    assert ingest.publication.issue == "10"
    assert partition_snapshot(ingest, "10", "east").status is PartitionStatus.CONFLICT

    correction = ingest.receive(
        json_catalog(
            "10", True, ["east", "west"], [json_entry("east", 3, True, ["c"])]
        ),
        SOURCE_URL,
    )
    assert correction.published is not None
    assert correction.published.issue == "10"
    assert partition_snapshot(ingest, "10", "east").status is PartitionStatus.READY


def test_conflicting_versions_quarantine_and_new_sequence_resolves():
    ingest = CatalogIngest()
    ingest.receive(
        json_catalog("10", True, ["east"], [json_entry("east", 2, True, ["a"])]),
        SOURCE_URL,
    )
    ingest.receive(
        html_catalog("10", True, ["east"], [html_entry("east", 2, True, ["a"])]),
        SOURCE_URL,
    )

    conflict = ingest.receive(
        html_catalog("10", True, ["east"], [html_entry("east", 3, True, ["a"])]),
        SOURCE_URL,
    )
    assert conflict.receipt.status is ReceiptStatus.CONFLICT
    assert ingest.conflict_evidence("10", "east")

    correction = ingest.receive(
        json_catalog("10", True, ["east"], [json_entry("east", 4, True, ["c"])]),
        SOURCE_URL,
    )
    assert correction.receipt.status is ReceiptStatus.ACCEPTED
    assert correction.published is not None
    fixed = correction.published.partitions[0]
    assert fixed.version == 4
    assert fixed.members == ("c",)
    assert fixed.representations[0].format is Format.JSON
    assert partition_snapshot(ingest, "10", "east").status is PartitionStatus.READY


def test_equal_versions_and_members_allow_two_representations():
    ingest = CatalogIngest()
    first = ingest.receive(
        json_catalog("10", True, ["east"], [json_entry("east", 2, True, ["a"])]),
        SOURCE_URL,
    )
    second = ingest.receive(
        html_catalog("10", True, ["east"], [html_entry("east", 2, True, ["a"])]),
        SOURCE_URL,
    )

    assert first.receipt.status is ReceiptStatus.ACCEPTED
    assert second.receipt.status is ReceiptStatus.ACCEPTED
    east = partition_snapshot(ingest, "10", "east")
    assert east.status is PartitionStatus.READY
    assert east.formats == (Format.HTML, Format.JSON)


def test_duplicate_representation_only_adds_receipt():
    ingest = CatalogIngest()
    payload = json_catalog("10", True, ["east"], [json_entry("east", 2, True, ["a"])])
    ingest.receive(payload, SOURCE_URL)

    duplicate = ingest.receive(payload, SOURCE_URL)

    assert duplicate.receipt.status is ReceiptStatus.DUPLICATE
    assert duplicate.published is None
    assert partition_snapshot(ingest, "10", "east").evidence_count == 1
    assert len(ingest.receipts) == 2
    assert [receipt.status for receipt in ingest.receipts] == [
        ReceiptStatus.ACCEPTED,
        ReceiptStatus.DUPLICATE,
    ]


def test_previous_issue_cannot_fill_missing_current_partition():
    ingest = CatalogIngest()
    ingest.receive(
        html_catalog(
            "9",
            True,
            ["east", "west"],
            [
                html_entry("east", 1, True, ["old-east"]),
                html_entry("west", 1, True, []),
            ],
        ),
        SOURCE_URL,
    )
    assert ingest.publication.issue == "9"

    ingest.receive(
        json_catalog(
            "10",
            True,
            ["east", "west"],
            [json_entry("east", 2, True, ["new-east"])],
        ),
        SOURCE_URL,
    )

    snapshot = ingest.snapshot("10")
    assert snapshot.complete is False
    assert snapshot.candidate is None
    assert partition_snapshot(ingest, "10", "west").status is PartitionStatus.PENDING
    assert ingest.publication.issue == "9"


def test_reopen_keeps_accepted_partitions_and_continues_pending():
    ingest = CatalogIngest()
    east_json = json_catalog(
        "10",
        False,
        ["east", "west"],
        [json_entry("east", 2, True, ["new-east"])],
    )
    ingest.receive(east_json, SOURCE_URL)
    assert ingest.publication is None

    reopened = CatalogIngest.from_dict(json.loads(json.dumps(ingest.to_dict())))

    assert reopened.publication is None
    assert partition_snapshot(reopened, "10", "east").status is PartitionStatus.READY
    assert partition_snapshot(reopened, "10", "west").status is PartitionStatus.PENDING

    repeated = reopened.receive(east_json, SOURCE_URL)
    assert repeated.receipt.status is ReceiptStatus.DUPLICATE
    assert partition_snapshot(reopened, "10", "east").evidence_count == 1

    completed = reopened.receive(
        html_catalog(
            "10",
            True,
            ["east", "west"],
            [html_entry("west", 2, True, [])],
        ),
        SOURCE_URL,
    )
    assert completed.receipt.status is ReceiptStatus.ACCEPTED
    assert completed.published is not None
    assert completed.published.issue == "10"
    assert reopened.publication.issue == "10"


def test_reopen_roundtrip_preserves_full_state_and_publication():
    ingest = CatalogIngest()
    ingest.receive(
        html_catalog(
            "9",
            True,
            ["east"],
            [html_entry("east", 1, True, ["old-east"])],
        ),
        SOURCE_URL,
    )
    ingest.receive(
        json_catalog(
            "10",
            True,
            ["east"],
            [json_entry("east", 2, True, ["new-east"])],
        ),
        SOURCE_URL,
    )

    data = json.loads(json.dumps(ingest.to_dict()))
    reopened = CatalogIngest.from_dict(data)

    assert reopened.to_dict() == ingest.to_dict()
    assert reopened.publication == ingest.publication
    assert reopened.snapshot("10") == ingest.snapshot("10")


def test_different_source_urls_are_kept_as_distinct_evidence():
    ingest = CatalogIngest()
    ingest.receive(
        json_catalog("10", True, ["east"], [json_entry("east", 2, True, ["a"])]),
        SOURCE_URL,
    )
    ingest.receive(
        html_catalog("10", True, ["east"], [html_entry("east", 2, True, ["a"])]),
        OTHER_URL,
    )

    evidence = ingest.evidence("10", "east")
    assert {decl.source_url for decl in evidence} == {SOURCE_URL, OTHER_URL}
    refs = ingest.publication.partitions[0].representations
    assert {ref.source_url for ref in refs} == {SOURCE_URL, OTHER_URL}
