import pytest

import xlrd
from xlrd.sheet import (
    NOTE_TARGET_CONFIRMED,
    NOTE_TARGET_WITHDRAWN,
    NOTE_TARGET_UNRESOLVED,
    Note,
    NoteConflict,
    NoteMap,
    XLRDError,
    export_note_index,
    export_note_reconciliation,
    note_target_from_note,
    reconcile_notes,
    verify_note_export,
)

from .biff8_builder import build_xls

SAME_TEXT = 'identical errata'


def open_sheet(sheets, **kwargs):
    options = dict(file_contents=build_xls(sheets))
    options.update(kwargs)
    book = xlrd.open_workbook(**options)
    return book, book.sheet_by_index(0)


def open_first(sheets, **kwargs):
    _, sheet = open_sheet(sheets, **kwargs)
    return sheet


def test_notes_with_identical_text_are_kept_separate():
    sheet = open_first([
        ('Sheet1',
         [(2, 0, 1, SAME_TEXT), (3, 1, 2, SAME_TEXT)],
         ()),
    ], formatting_info=True)

    assert len(sheet.note_list) == 2
    assert [note.note_id for note in sheet.note_list] == [1, 2]
    assert all(note.text == SAME_TEXT for note in sheet.note_list)
    # Distinct anchors mean distinct notes even though the text matches.
    assert sheet.note_map.notes_at_anchor(2, 0)[0].note_id == 1
    assert sheet.note_map.notes_at_anchor(3, 1)[0].note_id == 2
    assert sheet.note_map.note_by_id(1) is not sheet.note_map.note_by_id(2)


def test_anchor_and_display_positions_are_both_recorded():
    # Note 2 sits inside a merged range whose rendered cell is (2, 0).
    sheet = open_first([
        ('Sheet1',
         [(2, 0, 1, SAME_TEXT), (3, 1, 2, SAME_TEXT)],
         [(2, 5, 0, 3)]),
    ], formatting_info=True)

    edge_note = sheet.note_map.note_by_id(2)
    assert (edge_note.anchor_rowx, edge_note.anchor_colx) == (3, 1)
    assert (edge_note.display_rowx, edge_note.display_colx) == (2, 0)

    first_note = sheet.note_map.note_by_id(1)
    assert (first_note.anchor_rowx, first_note.anchor_colx) == (2, 0)
    assert (first_note.display_rowx, first_note.display_colx) == (2, 0)


def test_notes_sharing_a_display_cell_do_not_overwrite():
    # The original bug: a later note with the same displayed cell overwrote
    # the earlier note because only one note could occupy a coordinate.
    sheet = open_first([
        ('Sheet1',
         [(2, 0, 1, SAME_TEXT), (3, 1, 2, SAME_TEXT)],
         [(2, 5, 0, 3)]),
    ], formatting_info=True)

    displayed = sheet.note_map.notes_at_display(2, 0)
    assert sorted(note.note_id for note in displayed) == [1, 2]
    assert len({id(note) for note in displayed}) == 2


def test_legacy_cell_note_map_still_available():
    sheet = open_first([
        ('Sheet1', [(0, 0, 7, 'legacy')], ()),
    ], formatting_info=True)

    note = sheet.cell_note_map[(0, 0)]
    assert isinstance(note, Note)
    assert note.text == 'legacy'
    assert note.rowx == 0 and note.colx == 0


def test_note_index_works_without_formatting_info():
    sheet = open_first([
        ('Sheet1', [(1, 1, 3, 'plain')], ()),
    ])

    assert len(sheet.note_map) == 1
    note = sheet.note_map.note_by_id(3)
    assert note.text == 'plain'
    # No merged ranges are read without formatting_info, so display == anchor.
    assert (note.display_rowx, note.display_colx) == (1, 1)


def test_duplicate_note_id_is_rejected():
    note_map = NoteMap()
    first = Note()
    first.note_id = 5
    second = Note()
    second.note_id = 5
    note_map.add(first)
    with pytest.raises(XLRDError):
        note_map.add(second)


def test_reconcile_keep_maps_one_old_note_to_one_new_note():
    old_sheet = open_first([('S', [(0, 0, 1, 'a')], ())], formatting_info=True)
    new_sheet = open_first([('S', [(4, 0, 10, 'a')], ())], formatting_info=True)

    result = reconcile_notes(
        old_sheet.note_map, new_sheet.note_map,
        {1: {'action': 'keep', 'new_note_id': 10}},
    )

    assert len(result.confirmed) == 1
    old_id, target = result.confirmed[0]
    assert old_id == 1
    assert target.note.note_id == 10
    assert target.status == NOTE_TARGET_CONFIRMED
    assert [source.note_id for source in target.sources] == [1]
    assert result.conflicts == []
    assert result.withdrawn == []
    assert result.unresolved == []


def test_reconcile_conflict_when_two_old_notes_claim_one_new_note():
    old_sheet = open_first(
        [('S', [(0, 0, 1, 'a'), (1, 0, 2, 'b')], ())], formatting_info=True)
    new_sheet = open_first(
        [('S', [(4, 0, 10, 'a')], ())], formatting_info=True)

    result = reconcile_notes(
        old_sheet.note_map, new_sheet.note_map,
        {
            1: {'action': 'keep', 'new_note_id': 10},
            2: {'action': 'keep', 'new_note_id': 10},
        },
    )

    # Neither reading silently wins; the disputed confirmation is retracted.
    assert result.confirmed == []
    assert len(result.conflicts) == 1
    conflict = result.conflicts[0]
    assert isinstance(conflict, NoteConflict)
    assert (conflict.cell_rowx, conflict.cell_colx) == (4, 0)
    assert len(conflict.targets) == 2


def test_reconcile_withdrawn_target_needs_no_mapping():
    old_sheet = open_first([('S', [(0, 0, 1, 'a')], ())], formatting_info=True)
    new_sheet = open_first([('S', [], ())], formatting_info=True)

    result = reconcile_notes(
        old_sheet.note_map, new_sheet.note_map,
        {1: {'action': 'withdraw'}},
    )

    assert len(result.withdrawn) == 1
    assert result.withdrawn[0].status == NOTE_TARGET_WITHDRAWN
    assert result.confirmed == []
    assert result.conflicts == []


def test_reconcile_unresolved_when_evidence_is_incomplete():
    old_sheet = open_first(
        [('S', [(0, 0, 1, 'a'), (1, 0, 2, 'b')], ())], formatting_info=True)
    new_sheet = open_first([('S', [(2, 0, 20, 'a')], ())], formatting_info=True)

    # Note 2 has no directive: independent and neither kept nor withdrawn.
    result = reconcile_notes(
        old_sheet.note_map, new_sheet.note_map,
        {1: {'action': 'candidate', 'new_note_ids': [20], 'approved': True}},
    )

    assert [old_id for old_id, _ in result.confirmed] == [1]
    assert len(result.unresolved) == 1
    unresolved = result.unresolved[0]
    assert unresolved.status == NOTE_TARGET_UNRESOLVED
    assert unresolved.sources[0].note_id == 2


def test_reconcile_multiple_candidates_become_conflict():
    old_sheet = open_first([('S', [(0, 0, 1, 'a')], ())], formatting_info=True)
    new_sheet = open_first(
        [('S', [(2, 0, 20, 'a'), (3, 0, 21, 'a')], ())], formatting_info=True)

    result = reconcile_notes(
        old_sheet.note_map, new_sheet.note_map,
        {1: {'action': 'candidate', 'new_note_ids': [20, 21]}},
    )

    assert result.confirmed == []
    assert len(result.conflicts) == 1
    conflict = result.conflicts[0]
    assert len(conflict.targets) == 2
    # The candidates land on different cells, so no single cell is asserted;
    # both viable readings are retained instead.
    assert conflict.cell_rowx is None and conflict.cell_colx is None
    assert sorted(
        (t.anchor_rowx, t.anchor_colx) for t in conflict.targets
    ) == [(2, 0), (3, 0)]


def test_reconcile_rejects_missing_new_note():
    old_sheet = open_first([('S', [(0, 0, 1, 'a')], ())], formatting_info=True)
    new_sheet = open_first([('S', [], ())], formatting_info=True)

    with pytest.raises(XLRDError):
        reconcile_notes(
            old_sheet.note_map, new_sheet.note_map,
            {1: {'action': 'keep', 'new_note_id': 99}},
        )


def test_export_round_trip_and_verification():
    sheet = open_first([
        ('Sheet1',
         [(2, 0, 1, SAME_TEXT), (3, 1, 2, SAME_TEXT)],
         [(2, 5, 0, 3)]),
    ], formatting_info=True)

    records = export_note_index(sheet)
    assert verify_note_export(sheet, records) == []

    tampered = [dict(records[0])]
    tampered[0]['text'] = 'rewritten'
    mismatches = verify_note_export(sheet, tampered)
    assert any('text' in message for message in mismatches)
    # The dropped second note is also reported.
    assert any('missing from the export' in message for message in mismatches)

    bogus = [{'note_id': 999, 'text': 'x'}]
    assert any('not present in the XLS' in m for m in verify_note_export(sheet, bogus))


def test_reconciliation_export_is_plain_data():
    old_sheet = open_first(
        [('S', [(0, 0, 1, 'a'), (1, 0, 2, 'b')], ())], formatting_info=True)
    new_sheet = open_first(
        [('S', [(4, 0, 10, 'a')], ())], formatting_info=True)

    result = reconcile_notes(
        old_sheet.note_map, new_sheet.note_map,
        {1: {'action': 'keep', 'new_note_id': 10}},
    )
    exported = export_note_reconciliation(result)

    assert exported['confirmed'][0]['new_note_id'] == 10
    assert exported['confirmed'][0]['display'] == (4, 0)
    assert exported['confirmed'][0]['text'] == 'a'
    assert isinstance(exported['confirmed'][0]['text'], type(u'a'))


def test_on_demand_reload_rebuilds_note_index():
    book = xlrd.open_workbook(
        file_contents=build_xls([('S', [(0, 0, 1, 'a')], ())]),
        formatting_info=True, on_demand=True,
    )

    sheet = book.sheet_by_index(0)
    assert len(sheet.note_map) == 1
    book.unload_sheet(0)
    assert not book.sheet_loaded(0)

    reloaded = book.sheet_by_index(0)
    assert len(reloaded.note_list) == 1
    assert reloaded.note_map.note_by_id(1).text == 'a'


def test_on_demand_does_not_force_unrelated_sheets_into_memory():
    book = xlrd.open_workbook(
        file_contents=build_xls([
            ('First', [(0, 0, 1, 'a')], ()),
            ('Second', [(0, 0, 2, 'b')], ()),
        ]),
        formatting_info=True, on_demand=True,
    )

    assert not book.sheet_loaded(0)
    assert not book.sheet_loaded(1)
    first = book.sheet_by_index(0)
    assert book.sheet_loaded(0)
    assert not book.sheet_loaded(1)
    assert first.note_map.note_by_id(1).text == 'a'

    # A later permission change only touches the linked sheet; the already
    # inspected sheet remains queryable without reloading the whole workbook.
    book.unload_sheet(1)
    assert book.sheet_loaded(0)
    assert first.note_map.notes_at_anchor(0, 0)[0].note_id == 1


def test_workbook_can_be_reopened_and_reconciled_again():
    raw = build_xls([('S', [(0, 0, 1, 'a')], ())])
    first = xlrd.open_workbook(file_contents=raw, formatting_info=True)
    second = xlrd.open_workbook(file_contents=raw, formatting_info=True)

    first_note = first.sheet_by_index(0).note_map.note_by_id(1)
    second_note = second.sheet_by_index(0).note_map.note_by_id(1)
    target = note_target_from_note(second_note)
    assert (first_note.anchor_rowx, first_note.anchor_colx) == \
           (target.anchor_rowx, target.anchor_colx)


def test_later_permission_only_changes_the_linked_target():
    old_sheet = open_first(
        [('S', [(0, 0, 1, 'a'), (1, 0, 2, 'b')], ())], formatting_info=True)
    new_sheet = open_first(
        [('S', [(2, 0, 20, 'a'), (3, 0, 21, 'b')], ())], formatting_info=True)

    initial = reconcile_notes(
        old_sheet.note_map, new_sheet.note_map,
        {1: {'action': 'candidate', 'new_note_ids': [20], 'approved': False}},
    )
    # Before approval nothing is confirmed.
    assert initial.confirmed == []
    assert len(initial.unresolved) == 2

    # A later permission confirms the same candidate; only that linkage is
    # added, note 2 stays independent and unresolved.
    approved = reconcile_notes(
        old_sheet.note_map, new_sheet.note_map,
        {1: {'action': 'candidate', 'new_note_ids': [20], 'approved': True}},
    )
    assert [(old_id, target.note.note_id)
            for old_id, target in approved.confirmed] == [(1, 20)]
    assert [target.sources[0].note_id for target in approved.unresolved] == [2]
