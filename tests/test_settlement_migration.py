"""Tests for the settlement layout migration."""

import csv
import os

import xlrd

from settlement_migration import build_fixtures
from settlement_migration.build_fixtures import (
    LEGACY_DOC,
    LEGACY_SHEET,
    NEW_DOC,
    NEW_SHEET,
    TRANSITION_DOC,
    TRANSITION_SHEET,
)
from settlement_migration.ledger_io import load_signing_events
from settlement_migration.mini_xls import write_workbook
from settlement_migration.models import (
    EventType,
    LayoutVersion,
    RowRange,
    SigningEvent,
)
from settlement_migration.parser import parse_xls
from settlement_migration.run_migration import run
from settlement_migration.signing import SigningLedger


def _read_csv(path):
    with open(path, newline="", encoding="utf-8-sig") as handle:
        return list(csv.DictReader(handle))


def _build(tmp_path):
    incoming = str(tmp_path / "incoming")
    output = str(tmp_path / "output")
    build_fixtures.build(incoming)
    return incoming, output


# --------------------------------------------------------------------------- #
# Minimal BIFF8 writer
# --------------------------------------------------------------------------- #

def test_writer_roundtrips_merges_blanks_and_unicode(tmp_path):
    path = str(tmp_path / "w.xls")
    write_workbook(path, [{
        "name": "页A",
        "rows": [
            ["综合班(G-CREW-01)", "", "", ""],
            ["", "", "", ""],
            ["T-1", "千克", 2.5, 10],
        ],
        "merged": [(0, 2, 0, 4)],
    }])
    book = xlrd.open_workbook(path, formatting_info=True)
    sheet = book.sheet_by_index(0)
    assert sheet.merged_cells == [(0, 2, 0, 4)]
    assert sheet.nrows == 3
    assert sheet.cell_value(0, 0) == "综合班(G-CREW-01)"
    assert sheet.cell_value(2, 1) == "千克"
    assert sheet.cell_value(2, 2) == 2.5
    # Blank row is preserved as empty cells and does not crash parsing.
    assert sheet.row_values(1) == ["", "", "", ""]


def test_writer_supports_multiple_sheets(tmp_path):
    path = str(tmp_path / "w2.xls")
    write_workbook(path, [
        {"name": "S1", "rows": [["a", 1]]},
        {"name": "S2", "rows": [["b", 2]]},
    ])
    book = xlrd.open_workbook(path, formatting_info=True)
    assert [sheet.name for sheet in book.sheets()] == ["S1", "S2"]
    assert book.sheet_by_name("S2").cell_value(0, 0) == "b"


# --------------------------------------------------------------------------- #
# Parser
# --------------------------------------------------------------------------- #

def test_legacy_merged_title_inheritance_and_blank_rows(tmp_path):
    incoming, _ = _build(tmp_path)
    parsed = parse_xls(
        LEGACY_DOC, os.path.join(incoming, "legacy_settlement.xls"),
    )[0]
    assert parsed.layout_version == LayoutVersion.LEGACY_MERGED_TITLE

    crew01 = [t for t in parsed.transactions if t.group_code == "G-CREW-01"]
    # T-1001 x2, T-1002, T-1003, T-1004 -> blank row r3 did not split the group.
    assert sorted(t.trade_no for t in crew01) == [
        "T-1001", "T-1001", "T-1002", "T-1003", "T-1004",
    ]
    # The two-row merged title (r0-r1) is title area, never a trade row.
    assert all(t.source.rowx >= 2 for t in crew01)


def test_same_named_crews_keep_distinct_codes(tmp_path):
    incoming, _ = _build(tmp_path)
    legacy = parse_xls(
        LEGACY_DOC, os.path.join(incoming, "legacy_settlement.xls"),
    )[0]
    new = parse_xls(
        NEW_DOC, os.path.join(incoming, "new_settlement.xls"),
    )[0]
    codes = {
        section.group_code
        for section in legacy.sections + new.sections
        if section.group_name == "综合班"
    }
    assert codes == {"G-CREW-01", "G-CREW-02"}


def test_mixed_sheet_detects_both_layouts(tmp_path):
    incoming, _ = _build(tmp_path)
    parsed = parse_xls(
        TRANSITION_DOC, os.path.join(incoming, "transition_mixed.xls"),
    )[0]
    assert parsed.layout_version == LayoutVersion.MIXED_TRANSITION
    versions = {section.group_code: section.layout_version for section in parsed.sections}
    assert versions["G-DELTA-1"] == LayoutVersion.LEGACY_MERGED_TITLE
    assert versions["G-EPSILON-1"] == LayoutVersion.TWO_COLUMN


def test_unattributable_stray_row_is_quarantined(tmp_path):
    incoming, _ = _build(tmp_path)
    parsed = parse_xls(
        TRANSITION_DOC, os.path.join(incoming, "transition_mixed.xls"),
    )[0]
    assert len(parsed.quarantine) == 1
    assert parsed.quarantine[0]["source_rowx"] == 6
    assert "attributable crew" in parsed.quarantine[0]["reason"]


def test_section_boundaries_follow_subtotals(tmp_path):
    incoming, _ = _build(tmp_path)
    parsed = parse_xls(
        LEGACY_DOC, os.path.join(incoming, "legacy_settlement.xls"),
    )[0]
    by_code = {section.group_code: section for section in parsed.sections}
    assert by_code["G-CREW-01"].subtotal_rowx == 8
    assert (by_code["G-CREW-01"].row_lo, by_code["G-CREW-01"].row_hi) == (0, 9)
    assert (by_code["G-BETA-1"].row_lo, by_code["G-BETA-1"].row_hi) == (9, 13)
    assert "next=乙班" in by_code["G-CREW-01"].boundary_note


# --------------------------------------------------------------------------- #
# Signing ledger
# --------------------------------------------------------------------------- #

def _txn(group_code, doc_id, sheet, rowx, raw_unit=None):
    from settlement_migration.models import RawTransaction, SourceRef
    source = SourceRef(doc_id, sheet, rowx)
    return RawTransaction(
        source=source, trade_no=f"T-{rowx}", group_code=group_code,
        group_name="x", quantity=1, raw_unit=raw_unit, amount=1,
        covered_original_range=RowRange(0, 20),
        confirmation_version=LayoutVersion.LEGACY_MERGED_TITLE,
    )


def test_default_explicit_revoke_and_resign_chain():
    events = [
        SigningEvent("E1", 1, EventType.SIGN_DEFAULT, "G-CREW-01",
                     RowRange(0, 20), unit="千克"),
        SigningEvent("E2", 2, EventType.SIGN_UNIT, "G-CREW-01",
                     RowRange(0, 20),
                     txn_ref="d!s!r4", unit="吨"),
        SigningEvent("E3", 3, EventType.REVOKE_DEFAULT, "G-CREW-01",
                     RowRange(6, 20)),
        SigningEvent("E4", 4, EventType.RESIGN_UNIT, "G-CREW-01",
                     RowRange(6, 20),
                     txn_ref="d!s!r7", unit="千克"),
    ]
    ledger = SigningLedger(events)

    assert ledger.resolve(_txn("G-CREW-01", "d", "s", 2)).unit == "千克"
    explicit = ledger.resolve(_txn("G-CREW-01", "d", "s", 4))
    assert (explicit.unit, explicit.basis.value) == ("吨", "explicit_sign")
    revoked = ledger.resolve(_txn("G-CREW-01", "d", "s", 6))
    assert (revoked.unit, revoked.basis.value) == (None, "missing")
    resigned = ledger.resolve(_txn("G-CREW-01", "d", "s", 7))
    assert (resigned.unit, resigned.basis.value) == ("千克", "valid_resign")


def test_row_unit_beats_default_and_same_name_other_crew_isolated():
    events = [
        SigningEvent("E1", 1, EventType.SIGN_DEFAULT, "G-CREW-01",
                     RowRange(0, 20), unit="千克"),
    ]
    ledger = SigningLedger(events)
    with_unit = ledger.resolve(
        _txn("G-CREW-01", "d", "s", 9, raw_unit="吨"),
    )
    assert (with_unit.unit, with_unit.basis.value) == ("吨", "row_unit")

    other_crew = ledger.resolve(_txn("G-CREW-02", "d", "s", 1))
    assert (other_crew.unit, other_crew.basis.value) == (None, "missing")


def test_duplicate_event_id_applied_once():
    events = [
        SigningEvent("E1", 1, EventType.SIGN_DEFAULT, "G-CREW-01",
                     RowRange(0, 20), unit="千克"),
        SigningEvent("E1", 99, EventType.SIGN_DEFAULT, "G-CREW-01",
                     RowRange(0, 20), unit="千克"),
    ]
    ledger = SigningLedger(events)
    assert len(ledger.events) == 1


# --------------------------------------------------------------------------- #
# End-to-end migration
# --------------------------------------------------------------------------- #

def test_end_to_end_facts_and_unit_resolution(tmp_path):
    incoming, output = _build(tmp_path)
    result = run(incoming, output)
    assert len(result.facts) == 12

    by_id = {fact.txn_id: fact for fact in result.facts}

    def unit(doc, sheet, rowx):
        return by_id[f"{doc}!{sheet}!r{rowx}"].effective_unit

    # The original r2 send is replaced by the r5 correction (no r2 fact).
    assert f"{LEGACY_DOC}!{LEGACY_SHEET}!r2" not in by_id
    assert unit(LEGACY_DOC, LEGACY_SHEET, 5) == "千克"  # kept correction
    assert unit(LEGACY_DOC, LEGACY_SHEET, 4) == "吨"   # explicit approved unit
    assert unit(LEGACY_DOC, LEGACY_SHEET, 6) is None   # revoked, no re-sign
    assert unit(LEGACY_DOC, LEGACY_SHEET, 7) == "千克"  # valid re-sign
    assert unit(LEGACY_DOC, LEGACY_SHEET, 10) == "克"  # beta own default
    assert unit(LEGACY_DOC, LEGACY_SHEET, 11) == "千克"  # row unit
    assert unit(NEW_DOC, NEW_SHEET, 1) is None         # same name, not affected
    assert unit(NEW_DOC, NEW_SHEET, 2) == "吨"
    assert unit(TRANSITION_DOC, TRANSITION_SHEET, 1) == "千克"
    assert unit(TRANSITION_DOC, TRANSITION_SHEET, 7) is None


def test_duplicate_send_does_not_add_a_fact(tmp_path):
    incoming, output = _build(tmp_path)
    result = run(incoming, output)
    assert len(result.duplicates) == 1
    duplicate = result.duplicates[0]
    assert duplicate["kept_txn_id"].endswith("r5")
    assert duplicate["ignored_txn_id"].endswith("r2")
    t1001 = [f for f in result.facts if f.trade_no == "T-1001"]
    assert len(t1001) == 1
    assert t1001[0].amount == 1100.0  # correction value wins


def test_quarantine_and_reopen_manifest(tmp_path):
    incoming, output = _build(tmp_path)
    result = run(incoming, output)
    assert len(result.quarantine) == 1
    assert result.quarantine[0].txn_id.endswith("r6")

    by_sheet = {row["sheet_name"]: row for row in result.reopens}
    assert by_sheet[LEGACY_SHEET]["layout_version"] == "v1-legacy-merged-title"
    assert by_sheet[TRANSITION_SHEET]["layout_version"] == "v1v2-mixed-transition"
    assert by_sheet[NEW_SHEET]["layout_version"] == "v2-two-column"


def test_output_files_are_written_and_reopenable(tmp_path):
    incoming, output = _build(tmp_path)
    run(incoming, output)
    names = sorted(os.listdir(output))
    assert names == [
        "duplicate_sends.csv",
        "fact_transactions.csv",
        "quarantine.csv",
        "reopen_manifest.csv",
        "section_boundaries.csv",
    ]
    facts = _read_csv(os.path.join(output, "fact_transactions.csv"))
    assert len(facts) == 12
    boundaries = _read_csv(os.path.join(output, "section_boundaries.csv"))
    assert len(boundaries) == 6


def test_signing_csv_roundtrip(tmp_path):
    incoming, _ = _build(tmp_path)
    events = load_signing_events(
        os.path.join(incoming, "signing_events.csv"),
    )
    ids = [event.event_id for event in events]
    # Duplicate E1 delivery is present in the raw ledger file.
    assert ids.count("E1") == 2
    assert SigningLedger(events).events  # de-duplicated on load resolution
