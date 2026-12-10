import json
from pathlib import Path

from gsb_reconcile.cli import _normalize_baseline
from gsb_reconcile.html_source import convert_sources
from gsb_reconcile.ledger import Ledger, confirmed_totals, cutoffs as cutoff_fn
from gsb_reconcile.ledger import region_manifest, unresolved

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "fixtures"


def rows_for(*names, baseline=None):
    specs = [{"path": str(FIXTURES / name)} for name in names]
    pages = convert_sources(specs, root=ROOT)
    base = _normalize_baseline(json.loads(Path(baseline).read_text())) if baseline else None
    return pages, Ledger(pages["rows"], base).build()


def record(ledger, region, model, record_id):
    return ledger.records[(region, model, record_id)]


def test_a_region_totals_and_sources():
    pages, ledger = rows_for("sheet_a_base.html", "sheet_a_supplement.html")
    assert confirmed_totals(ledger) == {"南区": 7, "北区": 5}
    south = record(ledger, "南区", "A", "R-100")
    assert south.confirmed_quantity() == 4
    assert south.supplements[0]["qty"] == 4
    assert south.supplements[0]["origin"]["cells"]["qty"]["value"] == 4
    base = record(ledger, "南区", "A", "R-101")
    assert base.confirmed_quantity() == 3
    assert base.base_origin["cells"]["qty"]["value"] == 3
    north = record(ledger, "北区", "A", "R-200")
    assert north.confirmed_quantity() == 5
    assert north.supplement_total() == 5
    assert north.supplements[0]["origin"]["cells"]["qty"]["raw"] == "5 件"
    assert north.base_origin["cells"]["region"]["value"] == "北区"


def test_a_blank_starts_none_and_supplement_fills_it():
    _, ledger = rows_for("sheet_a_base.html", "sheet_a_supplement.html")
    south = record(ledger, "南区", "A", "R-100")
    assert south.base_kind == "explicit_blank"
    assert south.blanks[0]["kind"] == "explicit_blank"
    assert south.blanks[0]["origin"]["cells"]["qty"]["value"] is None
    assert south.confirmed_quantity() == 4


def test_a_blank_without_supplement_stays_none():
    _, ledger = rows_for("sheet_a_base.html")
    blank = record(ledger, "北区", "A", "R-200")
    assert blank.confirmed_quantity() is None
    assert blank.state() == "blank"
    assert blank.blank_origin()["cells"]["qty"]["kind"] == "explicit_blank"


def test_duplicate_page_does_not_create_new_record():
    pages, _ = rows_for("sheet_a_base.html", "sheet_a_supplement.html")
    twice = pages["rows"] + [dict(row) for row in pages["rows"]]
    ledger = Ledger(twice).build()
    assert len(ledger.records) == 3
    assert len(ledger.duplicates) >= len(pages["rows"])
    assert not ledger.page_duplicates


def test_b_conflict_first_base_retained_other_rows_publish():
    _, ledger = rows_for("sheet_b_conflict.html", "sheet_b_supplement_4.html", "sheet_b_supplement_6.html")
    conflict = record(ledger, "南区", "B", "R-300")
    assert conflict.confirmed_quantity() == 3
    assert conflict.state() == "conflict"
    quantities = set()
    for item in conflict.conflicts:
        if "quantities" in item:
            quantities.update(item["quantities"])
        if "current" in item:
            quantities.add(item["current"])
    assert quantities == {4, 6}
    blank = record(ledger, "南区", "B", "R-400")
    assert blank.state() == "blank"
    assert confirmed_totals(ledger) == {"南区": 3}


def test_b_cutoff_does_not_advance_conflict():
    result = build_cli(
        "sheet_b_conflict.html", "sheet_b_supplement_4.html", "sheet_b_supplement_6.html",
        cutoffs=["2026-11-01T23:00:00Z", "2026-11-02T23:00:00Z", "2026-11-03T23:00:00Z"],
    )
    for cutoff in result["cutoffs"][1:]:
        assert cutoff["totals"].get("南区", 0) == 3
        assert cutoff["records"]["南区/B/R-300"]["state"] in ("conflict", "confirmed")
        assert cutoff["records"]["南区/B/R-300"]["confirmed_quantity"] == 3


def test_supplement_history_before_first_page_is_symmetric():
    pages, ledger = rows_for(
        "history_supplement_6.html", "history_base.html",
        baseline=str(FIXTURES / "history_baseline.json"),
    )
    south = record(ledger, "南区", "H", "R-500")
    assert south.state() == "conflict"
    assert south.confirmed_quantity() == 3
    assert south.supplements == []
    assert any(item["event"] == "supplement_before_base" for item in ledger.history_events)
    assert record(ledger, "南区", "H", "R-502").confirmed_quantity() == 4
    assert confirmed_totals(ledger) == {"南区": 7}


def test_history_report_is_not_zeroed_or_rewritten():
    pages, ledger = rows_for(
        "history_supplement_6.html", "history_base.html",
        baseline=str(FIXTURES / "history_baseline.json"),
    )
    old = record(ledger, "南区", "H", "R-502")
    assert old.baseline["confirmed_quantity"] == 4
    assert old.confirmed_quantity() == 4
    assert old.state() != "withdrawn"


def test_group_boundary_prevents_span_inheritance():
    pages, ledger = rows_for("sheet_d_groupboundary.html")
    rows = pages["rows"]
    north = [row for row in rows if row["record_id"] == "R-900" and row["region"] == "北区"]
    assert len(north) == 1
    assert north[0]["fields"]["region"]["kind"] == "explicit"
    assert north[0]["fields"]["region"]["value"] == "北区"
    south = [row for row in rows if row["record_id"] == "R-901"]
    assert south[0]["fields"]["region"]["kind"] == "inherited"
    assert south[0]["fields"]["model"]["value"] == "A"
    grid_g0 = next(g for g in pages["grids"] if g["group_index"] == 0)
    assert grid_g0["row_count"] == 3
    grid_g1 = next(g for g in pages["grids"] if g["group_index"] == 1)
    assert grid_g1["row_count"] == 2
    north_row = [r for r in rows if r["record_id"] == "R-900" and r["region"] == "北区"][0]
    south_row = [r for r in rows if r["record_id"] == "R-901"][0]
    assert south_row["fields"]["region"]["span"]["requested_rowspan"] == 3
    assert south_row["fields"]["region"]["span"]["rowspan"] == 2
    assert south_row["fields"]["region"]["span"]["clamped"] is True
    north_cell = north_row["fields"]["region"]["span"]
    assert north_cell["requested_rowspan"] == 1
    assert north_cell["rowspan"] == 1
    assert north_cell["clamped"] is False
    assert north_row["group_index"] == 1


def test_withdrawal_requires_signed_target_version():
    _, ledger = rows_for("withdraw_base.html", "withdraw_supplement.html", "withdraw_unversioned.html")
    r602 = record(ledger, "南区", "W", "R-602")
    assert r602.state() == "conflict"
    assert r602.confirmed_quantity() == 2
    assert r602.withdrawn is False
    assert any("publication signature" in item["reason"] for item in r602.deferred)
    r600 = record(ledger, "南区", "W", "R-600")
    assert r600.state() == "conflict"
    assert any("no version signature" in item["reason"] for item in r600.deferred)
    r700 = record(ledger, "北区", "W", "R-700")
    assert r700.confirmed_quantity() == 6
    assert r700.state() == "confirmed"
    assert r700.base_quantity == 5
    assert sum(item["qty"] for item in r700.supplements) == 1


def test_same_number_full_return_is_only_effective_with_marker_and_version():
    _, ledger = rows_for("sheet_e_same_number_base.html", "sheet_e_same_number_return.html")
    r800 = record(ledger, "南区", "E", "R-800")
    assert r800.state() == "withdrawn"
    assert r800.confirmed_quantity() == 0
    _, ledger2 = rows_for("sheet_e_same_number_base.html", "sheet_e_same_number_return_bare.html")
    r800b = record(ledger2, "南区", "E", "R-800")
    assert r800b.state() == "conflict"
    assert r800b.confirmed_quantity() == 4
    assert any("does not name a version" in item["reason"] for item in r800b.deferred)


def test_supplement_first_blank_base_keeps_fill_and_origin():
    _, ledger = rows_for("supp_first_base.html", "supp_first_supplement.html")
    r1100 = record(ledger, "南区", "S", "R-1100")
    assert r1100.confirmed_quantity() == 4
    assert r1100.state() == "confirmed"
    assert r1100.base_kind == "explicit_blank"
    assert r1100.blank_origin() is not None
    assert r1100.supplement_total() == 4
    r1101 = record(ledger, "南区", "S", "R-1101")
    assert r1101.confirmed_quantity() == 2


def test_published_cutoffs_are_monotonic_and_reopenable():
    result = build_cli(
        "sheet_f_published_cutoffs.html", "sheet_f_supplement_day2.html", "sheet_f_supplement_day3.html",
        cutoffs=["2026-11-01T23:00:00Z", "2026-11-02T23:00:00Z", "2026-11-03T23:00:00Z"],
    )
    labels = [item["cutoff"] for item in result["cutoffs"]]
    assert labels == sorted(labels)
    assert result["cutoffs"][0]["totals"]["南区"] == 5
    assert result["cutoffs"][1]["totals"]["南区"] == 10
    assert result["cutoffs"][2]["totals"] == {"南区": 10, "北区": 3}
    blob = json.dumps(result["cutoffs"], ensure_ascii=False)
    assert "R-1001" in blob and "blank" in blob
    assert result["cutoffs"][0]["excluded"]
    assert not result["cutoffs"][-1]["excluded"]


def test_continuation_group_page_is_distinct():
    pages, ledger = rows_for("sheet_d_groupboundary.html")
    pages_seen = {row["page_no"] for row in pages["rows"]}
    assert {2, 3} <= pages_seen
    north = [row for row in pages["rows"] if row["region"] == "北区"]
    assert any(row["page_no"] == 3 for row in north)


def test_same_page_multiple_table_groups_keep_page_number():
    pages, _ = rows_for("sheet_a_supplement.html")
    assert pages["grids"]
    assert all(g["page_no"] == 2 for g in pages["grids"])


def test_repeat_preview_is_ignored_and_next_page_counts():
    _, ledger = rows_for("sheet_c_repeat_preview.html")
    assert confirmed_totals(ledger) == {"南区": 7}
    assert ledger.ignored
    assert record(ledger, "南区", "C", "R-800").confirmed_quantity() == 4


def test_cutoff_comparison_has_no_backwards_moves():
    from gsb_reconcile.ledger import compare_cutoffs, cutoff_monotonicity
    result = build_cli(
        "sheet_f_published_cutoffs.html", "sheet_f_supplement_day2.html", "sheet_f_supplement_day3.html",
        cutoffs=["2026-11-01T23:00:00Z", "2026-11-02T23:00:00Z", "2026-11-03T23:00:00Z"],
    )
    left, right = result["cutoffs"][0], result["cutoffs"][2]
    diff = compare_cutoffs(left, right)
    assert diff["南区/F/R-1001"] == {"from": None, "to": 2}
    assert cutoff_monotonicity(result["cutoffs"]) == []


def test_formal_withdrawal_is_recoverable_at_cutoffs():
    result = build_cli(
        "sheet_e_same_number_base.html", "sheet_e_same_number_return.html",
        cutoffs=["2026-11-01T23:00:00Z", "2026-11-03T23:00:00Z"],
    )
    assert result["cutoffs"][0]["records"]["南区/E/R-800"]["confirmed_quantity"] == 4
    assert result["cutoffs"][1]["records"]["南区/E/R-800"]["confirmed_quantity"] == 0
    assert result["cutoffs"][1]["formal_withdrawals"][0]["record_id"] == "R-800"
    assert result["cutoffs"][1]["formal_withdrawals"][0]["origin"] is not None


def test_multiple_distinct_supplements_after_base_do_not_sum():
    result = build_cli("sheet_b_conflict.html", "sheet_b_supplement_4.html", "sheet_b_supplement_6.html")
    item = [
        entry for entry in result["manifest"]["regions"]["南区"]["records"]
        if entry["record_id"] == "R-300"
    ][0]
    assert item["state"] == "conflict"
    assert item["confirmed_quantity"] == 3


def test_unresolved_source_is_traceable_to_cell():
    result = build_cli("sheet_b_conflict.html", "sheet_b_supplement_4.html", "sheet_b_supplement_6.html")
    source = result["unresolved"][0]["sources"]
    kinds = {item["kind"] for item in source}
    assert "base" in kinds
    assert any(kind in kinds for kind in ("conflicting_supplement", "deferred"))
    for item in source:
        assert item["origin"]["cells"]["qty"]["cell_id"]


def test_cutoff_entries_carry_origins_and_included_pages():
    result = build_cli(
        "sheet_f_published_cutoffs.html", "sheet_f_supplement_day2.html", "sheet_f_supplement_day3.html",
        cutoffs=["2026-11-01T23:00:00Z", "2026-11-02T23:00:00Z", "2026-11-03T23:00:00Z"],
    )
    for cutoff in result["cutoffs"]:
        for key, item in cutoff["records"].items():
            if item["state"] == "confirmed":
                assert item["base"]["origin"] is not None or item["supplements"]
            if item["state"] == "blank":
                assert item["blank_origin"] is not None
        assert "included" in cutoff and "excluded" in cutoff
        assert "formal_withdrawals" in cutoff and "blank_records" in cutoff


def test_manifest_is_reopenable_json():
    result = build_cli("sheet_a_base.html", "sheet_a_supplement.html")
    assert result["schema"] == "gsb-reconcile/v1"
    assert result["manifest"]["totals"] == {"北区": 5, "南区": 7}
    blob = json.dumps(result, ensure_ascii=False, sort_keys=True)
    reopened = json.loads(blob)
    assert reopened["manifest"]["totals"] == result["manifest"]["totals"]
    assert reopened["grids"] == result["grids"]


def test_north_supplement_does_not_inherit_south_region():
    result = build_cli("sheet_a_base.html", "sheet_a_supplement.html")
    north = [
        item for item in result["manifest"]["regions"]["北区"]["records"]
        if item["record_id"] == "R-200"
    ][0]
    assert north["origin"]["cells"]["region"]["value"] == "北区"
    assert north["origin"]["cells"]["model"]["value"] == "A"
    assert north["supplement_origins"]


def test_horizontal_span_marks_following_column_inherited():
    pages, _ = rows_for("sheet_d_groupboundary.html")
    south = [r for r in pages["rows"] if r["record_id"] == "R-900" and r["region"] == "南区"][0]
    assert south["fields"]["region"]["kind"] == "explicit"
    assert south["fields"]["model"]["kind"] == "explicit"


def test_source_row_and_cell_anchor_are_reopenable():
    pages, _ = rows_for("sheet_a_base.html")
    for row in pages["rows"]:
        cells = row["fields"]
        assert cells["record"]["cell_id"]
        assert cells["record"]["anchor"] is not None
    for grid in pages["grids"]:
        for cell in grid["cells"]:
            assert cell["source_row"] >= 1
            assert cell["cell_id"].startswith(grid["group_id"])


def test_reopen_and_compare_cutoffs():
    from gsb_reconcile.ledger import reopen_manifest, compare_cutoffs
    result = build_cli(
        "sheet_f_published_cutoffs.html", "sheet_f_supplement_day2.html", "sheet_f_supplement_day3.html",
        cutoffs=["2026-11-01T23:00:00Z", "2026-11-02T23:00:00Z", "2026-11-03T23:00:00Z"],
    )
    reopened = reopen_manifest(result["manifest"])
    assert reopened["totals"] == result["manifest"]["totals"]
    diff = compare_cutoffs(result["cutoffs"][0], result["cutoffs"][1])
    assert diff["南区/F/R-1000"] == {"from": 5, "to": 8}


def test_unresolved_does_not_block_other_rows():
    result = build_cli("sheet_b_conflict.html", "sheet_b_supplement_4.html", "sheet_b_supplement_6.html")
    assert result["unresolved"]
    assert all(item["state"] != "confirmed" for item in result["unresolved"])
    assert result["manifest"]["totals"]["南区"] == 3


def build_cli(*names, cutoffs=None):
    cutoff_labels = cutoffs or ["2026-11-03T00:00:00Z", "2026-11-04T00:00:00Z"]
    specs = [{"path": str(FIXTURES / name)} for name in names]
    pages = convert_sources(specs, root=ROOT)
    baseline = None
    if any(name.startswith("history") for name in names):
        baseline = _normalize_baseline(
            json.loads((FIXTURES / "history_baseline.json").read_text())
        )
    ledger = Ledger(pages["rows"], baseline).build()
    return {
        "schema": "gsb-reconcile/v1",
        "documents": pages["documents"],
        "pages": pages["pages"],
        "grids": pages["grids"],
        "rows": pages["rows"],
        "manifest": region_manifest(ledger),
        "unresolved": unresolved(ledger),
        "cutoffs": cutoff_fn(pages["rows"], cutoff_labels, baseline),
    }
