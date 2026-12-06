from __future__ import annotations

from pathlib import Path

import pytest

from parsel.catalog_import import (
    CatalogImport,
    CatalogImportError,
    DuplicateClaim,
    read_batch_catalog,
    read_old_catalog,
    read_reconciliation,
)

FIXTURES = Path(__file__).parent / "fixtures" / "catalog"


def load_old(name: str = "old-1.html") -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def load_batch(name: str = "batch-1.html") -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def load_reconciliation_page(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def make_importer() -> CatalogImport:
    importer = CatalogImport()
    importer.load_old("old-1.html", load_old())
    importer.load_batch("batch-1.html", load_batch())
    return importer


def reconciliation(
    claim_id: str,
    signature: int,
    action: str,
    old_variant: str,
    old_position: int,
    official: str,
    batch_variant: str,
    batch_position: int,
    *,
    description: str = "同一说明",
    old_edition: str = "OLD-1",
    old_supplier: str = "SUP",
    old_article: str = "A-77",
    batch_edition: str = "B-1",
) -> str:
    return f"""
<section data-role="reconciliation">
  <div data-kind="acknowledgment" data-claim-id="{claim_id}"
       data-signature="{signature}" data-action="{action}">
    <span class="old-edition">{old_edition}</span>
    <span class="old-supplier">{old_supplier}</span>
    <span class="old-article">{old_article}</span>
    <span class="old-variant">{old_variant}</span>
    <span class="old-position">{old_position}</span>
    <p class="description">{description}</p>
    <span class="batch-edition">{batch_edition}</span>
    <span class="official-number">{official}</span>
    <span class="batch-variant">{batch_variant}</span>
    <span class="batch-position">{batch_position}</span>
    <p class="batch-description">{description}</p>
  </div>
</section>
"""


def import_text(importer: CatalogImport, page_id: str, text: str):
    page = importer.load_reconciliation(page_id, text)
    return importer.import_page(page)


def _ack(
    claim_id: str,
    signature: int,
    action: str,
    old_variant: str,
    old_position: int,
    official: str,
    batch_variant: str,
    batch_position: int,
) -> str:
    return f'<div data-kind="acknowledgment" data-claim-id="{claim_id}" data-signature="{signature}" data-action="{action}"><span class="old-edition">OLD-1</span><span class="old-supplier">SUP</span><span class="old-article">A-77</span><span class="old-variant">{old_variant}</span><span class="old-position">{old_position}</span><p class="description">同一说明</p><span class="batch-edition">B-1</span><span class="official-number">{official}</span><span class="batch-variant">{batch_variant}</span><span class="batch-position">{batch_position}</span><p class="batch-description">同一说明</p></div>'


class TestCatalogReading:
    def test_equal_descriptions_stay_distinct_rows(self) -> None:
        rows = read_old_catalog(load_old(), "old-1.html")
        assert [row.location.variant for row in rows] == ["L1", "L2"]
        assert [row.location.description for row in rows] == ["同一说明", "同一说明"]
        assert [row.location.position for row in rows] == [1, 2]

    def test_batch_rows_are_read_by_official_and_variant(self) -> None:
        rows = read_batch_catalog(load_batch(), "batch-1.html")
        assert [(row.location.article, row.location.variant) for row in rows] == [
            ("G1", "B1"),
            ("G2", "B2"),
        ]
        assert all(row.location.description == "同一说明" for row in rows)

    def test_node_paths_are_evaluable_selectors(self) -> None:
        importer = make_importer()
        rows = importer.old_rows("OLD-1")
        first = rows[0]
        selector = importer._old_pages[first.page_id]
        nodes = selector.xpath(first.node_path)
        assert len(nodes) == 1
        assert nodes[0].xpath("string(@data-variant)").get() == first.location.variant

    def test_reconciliation_requires_explicit_variant_and_position(self) -> None:
        page = read_reconciliation(
            reconciliation("C1", 1, "accept", "L2", 2, "G1", "B1", 1),
            "ack.html",
        )
        claim = page.claims[0]
        assert claim.old_location.variant == "L2"
        assert claim.old_location.position == 2
        assert claim.official == "G1"
        assert claim.batch_location.variant == "B1"
        assert claim.signature == 1

    def test_missing_old_position_is_not_inferred(self) -> None:
        text = reconciliation("C1", 1, "accept", "L2", 2, "G1", "B1", 1).replace(
            '<span class="old-position">2</span>', ""
        )
        with pytest.raises(CatalogImportError, match="old-position"):
            read_reconciliation(text, "ack.html")

    def test_duplicate_catalog_delivery_keeps_source_history(self) -> None:
        importer = make_importer()
        importer.load_old("old-1-supplement.html", load_old())
        sources = importer.old_sources(("OLD-1", "SUP", "A-77", "L2"))
        assert [source.page_id for source in sources] == [
            "old-1.html",
            "old-1-supplement.html",
        ]

    def test_warehouse_rows_keep_every_source_after_supplement(self) -> None:
        importer = make_importer()
        import_text(
            importer,
            "reconciliation-1.html",
            load_reconciliation_page("reconciliation-1.html"),
        )
        importer.load_old(
            "old-1-supplement.html",
            """
<section data-role="old-catalog" data-edition="OLD-1" data-supplier="SUP">
  <article data-kind="variant" data-article="A-77" data-variant="L1"
           data-position="1"><p class="description">同一说明</p></article>
</section>
""",
        )
        late = reconciliation("C8", 2, "accept", "L1", 1, "G1", "B1", 1)
        import_text(importer, "late.html", late)
        rows = {row["variant"]: row for row in importer.warehouse_rows("OLD-1")}
        assert [source["page"] for source in rows["L1"]["sources"]] == [
            "old-1.html",
            "old-1-supplement.html",
        ]
        assert importer.official_at(("OLD-1", "SUP", "A-77", "L1")) is None
        assert importer.official_at(("OLD-1", "SUP", "A-77", "L2")) == "G1"

    def test_conflicting_duplicate_catalog_row_is_rejected(self) -> None:
        importer = make_importer()
        conflict = load_old().replace(
            'data-variant="L2" data-position="2"',
            'data-variant="L2" data-position="9"',
        )
        with pytest.raises(CatalogImportError, match="conflicting duplicate"):
            importer.load_old("old-1-late.html", conflict)


class TestVerification:
    def test_only_old_record_resolves_first(self) -> None:
        importer = make_importer()
        result = import_text(
            importer,
            "reconciliation-1.html",
            load_reconciliation_page("reconciliation-1.html"),
        )
        assert [revision.revision for revision in result.applied] == [1]
        report = importer.report_old("OLD-1")
        rows = {row["variant"]: row for row in report["rows"]}
        assert rows["L2"]["official"] == "G1"
        assert rows["L2"]["revision"] == 1
        assert rows["L1"]["official"] is None
        assert rows["L1"]["revision"] is None

    def test_claim_cannot_rest_on_description_alone(self) -> None:
        importer = make_importer()
        text = reconciliation("C9", 1, "accept", "L2", 2, "G1", "B1", 1)
        moved = text.replace(
            '<span class="old-position">2</span>',
            '<span class="old-position">1</span>',
        )
        result = import_text(importer, "position-only.html", moved)
        assert result.applied == []
        assert "old position does not match" in result.rejected[0].reason

    def test_unverified_claim_is_rejected(self) -> None:
        importer = make_importer()
        text = reconciliation("C9", 1, "accept", "L9", 2, "G1", "B1", 1)
        result = import_text(importer, "bad.html", text)
        assert result.applied == []
        assert len(result.rejected) == 1
        assert "not in a loaded old catalog" in result.rejected[0].reason

    def test_claim_mixing_description_is_rejected(self) -> None:
        importer = make_importer()
        text = reconciliation(
            "C9", 1, "accept", "L2", 2, "G1", "B1", 1, description="另一个说明"
        )
        result = import_text(importer, "bad.html", text)
        assert result.applied == []
        assert "description does not match" in result.rejected[0].reason

    def test_same_order_without_variant_cannot_join(self) -> None:
        importer = make_importer()
        importer.load_old(
            "old-1-extra.html",
            """
<section data-role="old-catalog" data-edition="OLD-1" data-supplier="SUP">
  <article data-kind="variant" data-article="A-77" data-variant="L3"
           data-position="3"><p class="description">同一说明</p></article>
</section>
""",
        )
        text = reconciliation("C1", 1, "accept", "L2", 2, "G1", "B1", 1)
        result = import_text(importer, "first.html", text)
        assert result.applied
        text = reconciliation("C2", 1, "accept", "L3", 3, "G1", "B1", 1)
        result = import_text(importer, "second.html", text)
        assert result.applied == []
        assert importer.official_at(("OLD-1", "SUP", "A-77", "L2")) == "G1"


class TestWithdrawal:
    def test_withdrawal_and_swap_keep_old_report_reproducible(self) -> None:
        importer = make_importer()
        import_text(
            importer,
            "reconciliation-1.html",
            load_reconciliation_page("reconciliation-1.html"),
        )
        before = importer.report_old("OLD-1")
        assert [(row["variant"], row["official"]) for row in before["rows"]] == [
            ("L1", None),
            ("L2", "G1"),
        ]

        result = import_text(
            importer,
            "reconciliation-2.html",
            load_reconciliation_page("reconciliation-2.html"),
        )
        assert [revision.revision for revision in result.applied] == [2, 3, 4]
        replay = importer.report_old("OLD-1", cutoff=1)
        assert replay["rows"] == before["rows"]
        assert [entry["revision"] for entry in replay["history"]] == [1]
        after = importer.report_old("OLD-1")
        assert [(row["variant"], row["official"]) for row in after["rows"]] == [
            ("L1", "G1"),
            ("L2", "G2"),
        ]

    def test_withdrawal_revision_points_at_superseded_revision(self) -> None:
        importer = make_importer()
        import_text(
            importer,
            "reconciliation-1.html",
            load_reconciliation_page("reconciliation-1.html"),
        )
        import_text(
            importer,
            "reconciliation-2.html",
            load_reconciliation_page("reconciliation-2.html"),
        )
        withdrawal = importer.revisions[1]
        assert withdrawal.action == "withdraw"
        assert withdrawal.supersedes == 1
        assert importer.attribution_at(("OLD-1", "SUP", "A-77", "L2"), cutoff=1)
        assert importer.attribution_at(("OLD-1", "SUP", "A-77", "L2"), cutoff=2) is None

    def test_batch_source_goes_to_correct_variant_after_swap(self) -> None:
        importer = make_importer()
        import_text(
            importer,
            "reconciliation-1.html",
            load_reconciliation_page("reconciliation-1.html"),
        )
        import_text(
            importer,
            "reconciliation-2.html",
            load_reconciliation_page("reconciliation-2.html"),
        )
        report = importer.report_batch("B-1")
        rows = {
            group["official"]: row
            for group in report["groups"]
            for row in group["rows"]
        }
        assert rows["G1"]["old_variant"] == "L1"
        assert rows["G2"]["old_variant"] == "L2"
        assert rows["G1"]["evidence"]["old_path"].find("L1") >= 0
        assert rows["G2"]["evidence"]["old_path"].find("L2") >= 0

    def test_withdrawal_cannot_target_a_different_official(self) -> None:
        importer = make_importer()
        import_text(
            importer,
            "reconciliation-1.html",
            load_reconciliation_page("reconciliation-1.html"),
        )
        text = reconciliation("C9", 2, "withdraw", "L2", 2, "G2", "B2", 2)
        result = import_text(importer, "bad-withdraw.html", text)
        assert result.applied == []
        assert "joined to 'G1'" in result.rejected[0].reason

    def test_withdrawal_of_unjoined_location_is_rejected(self) -> None:
        importer = make_importer()
        text = reconciliation("C9", 1, "withdraw", "L2", 2, "G1", "B1", 1)
        result = import_text(importer, "bad-withdraw.html", text)
        assert result.applied == []
        assert "no accepted revision" in result.rejected[0].reason


class TestPublication:
    def test_publication_lists_each_official_group_once(self) -> None:
        importer = make_importer()
        import_text(
            importer,
            "reconciliation-1.html",
            load_reconciliation_page("reconciliation-1.html"),
        )
        publication = importer.publication("B-1")
        groups = publication["groups"]
        assert len(groups) == len({group["official"] for group in groups})
        by_official = {group["official"]: group for group in groups}
        assert by_official["G1"]["status"] == "published"
        assert by_official["G2"]["status"] == "pending"


class TestReplayAndCollision:
    def test_repeated_reconciliation_does_not_duplicate_join(self) -> None:
        importer = make_importer()
        import_text(
            importer,
            "reconciliation-1.html",
            load_reconciliation_page("reconciliation-1.html"),
        )
        text = load_reconciliation_page("reconciliation-2.html")
        import_text(importer, "first.html", text)
        revisions = len(importer.revisions)
        result = import_text(importer, "replayed.html", text)
        assert result.applied == []
        assert len(result.duplicates) == 3
        assert len(importer.revisions) == revisions

    def test_replay_under_another_page_id_is_still_a_replay(self) -> None:
        importer = make_importer()
        text = load_reconciliation_page("reconciliation-1.html")
        import_text(importer, "delivery-a.html", text)
        result = import_text(importer, "delivery-b.html", text)
        assert result.applied == []
        assert len(result.duplicates) == 1
        assert len(importer.revisions) == 1

    def test_repeated_single_claim_is_rejected_directly(self) -> None:
        importer = make_importer()
        page = importer.load_reconciliation(
            "first.html", load_reconciliation_page("reconciliation-1.html")
        )
        importer.import_page(page)
        with pytest.raises(DuplicateClaim):
            importer.apply(page.claims[0], page=page)

    def test_late_old_page_cannot_rejoin_same_official(self) -> None:
        importer = make_importer()
        import_text(
            importer,
            "reconciliation-1.html",
            load_reconciliation_page("reconciliation-1.html"),
        )
        importer.load_old(
            "old-1-supplement.html",
            """
<section data-role="old-catalog" data-edition="OLD-1" data-supplier="SUP">
  <article data-kind="variant" data-article="A-77" data-variant="L1"
           data-position="1"><p class="description">同一说明</p></article>
</section>
""",
        )
        text = reconciliation("C8", 2, "accept", "L1", 1, "G1", "B1", 1)
        result = import_text(importer, "late.html", text)
        assert result.applied == []
        assert "already joined" in result.rejected[0].reason
        assert importer.official_at(("OLD-1", "SUP", "A-77", "L1")) is None
        assert importer.official_at(("OLD-1", "SUP", "A-77", "L2")) == "G1"

    def test_same_order_collision_holds_only_its_group(self) -> None:
        importer = CatalogImport()
        importer.load_old("old-1.html", load_old())
        importer.load_batch("batch-1.html", load_batch())
        importer.load_batch(
            "batch-2.html",
            """
<section data-role="batch-catalog" data-edition="B-2" data-supplier="SUP">
  <article data-kind="batch-variant" data-official="G5" data-variant="C1"
           data-position="1"><p class="description">另一说明</p></article>
  <article data-kind="batch-variant" data-official="G5" data-variant="C2"
           data-position="2"><p class="description">另一说明</p></article>
</section>
""",
        )
        importer.load_old(
            "old-2.html",
            """
<section data-role="old-catalog" data-edition="OLD-2" data-supplier="SUP">
  <article data-kind="variant" data-article="A-88" data-variant="M1"
           data-position="1"><p class="description">另一说明</p></article>
  <article data-kind="variant" data-article="A-88" data-variant="M2"
           data-position="2"><p class="description">另一说明</p></article>
</section>
""",
        )
        text = (
            '<section data-role="reconciliation">'
            + _ack("C1", 1, "accept", "L2", 2, "G1", "B1", 1)
            + _ack("C2", 1, "accept", "L1", 1, "G1", "B1", 1)
            + '<div data-kind="acknowledgment" data-claim-id="D1" data-signature="1" data-action="accept"><span class="old-edition">OLD-2</span><span class="old-supplier">SUP</span><span class="old-article">A-88</span><span class="old-variant">M1</span><span class="old-position">1</span><p class="description">另一说明</p><span class="batch-edition">B-2</span><span class="official-number">G5</span><span class="batch-variant">C1</span><span class="batch-position">1</span><p class="batch-description">另一说明</p></div>'
            + "</section>"
        )
        result = import_text(importer, "collision.html", text)
        held = [group.group for group in result.held]
        assert ("B-1", "G1") in held
        assert [revision.official for revision in result.applied] == ["G5"]
        publication = importer.publication("B-1")
        statuses = {
            group["official"]: group["status"] for group in publication["groups"]
        }
        assert statuses["G1"] == "held"
        assert statuses["G2"] == "pending"


def test_cli_report(tmp_path: str, capsys: pytest.CaptureFixture[str]) -> None:
    from parsel.catalog_import.__main__ import main  # noqa: PLC0415

    old = FIXTURES / "old-1.html"
    batch = FIXTURES / "batch-1.html"
    ack = FIXTURES / "reconciliation-1.html"
    code = main(
        [
            "--old",
            str(old),
            "--batch",
            str(batch),
            "--reconciliation",
            str(ack),
            "--report",
            "old",
            "--edition",
            "OLD-1",
        ]
    )
    assert code == 0
    output = capsys.readouterr().out
    assert '"official": "G1"' in output
    assert '"official": null' in output
