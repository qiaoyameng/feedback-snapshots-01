# -*- coding: utf-8 -*-
"""
Tests for physical cell provenance, banker's-rounded postings, sparse
column materialisation and signed-net ticket balancing.
"""

import struct
from decimal import Decimal
from unittest import TestCase

import pytest
import xlrd
from xlrd.biffh import (
    XL_CELL_BLANK, XL_CELL_EMPTY, XL_CELL_NUMBER, XL_NUMBER, XL_RK,
)
from xlrd.provenance import (
    AdjustmentRule, CellProvenance, Ticket, TicketConflictError,
    bankers_round_2, is_exact_half_cent, rk_storage_kind,
    DISPLAY_FORMULA_CACHE, DISPLAY_MULRK, DISPLAY_NUMBER_DOUBLE, DISPLAY_RK,
    ROUNDING_RULE,
    STORAGE_IEEE754_DOUBLE, STORAGE_RK_SCALED_INTEGER,
)
from xlrd.sheet import unpack_RK

from .helpers import from_sample


class TestCellProvenance(TestCase):

    def setUp(self):
        self.book = xlrd.open_workbook(
            from_sample('profiles.xls'), provenance=True)
        self.sheet = self.book.sheet_by_name('PROFILELEVELS')
        self.plain_book = xlrd.open_workbook(from_sample('profiles.xls'))
        self.plain_sheet = self.plain_book.sheet_by_name('PROFILELEVELS')

    def test_every_materialised_cell_has_physical_origin(self):
        self.assertTrue(self.sheet.provenance_map)
        for (rowx, colx), provenance in self.sheet.provenance_map.items():
            self.assertEqual(provenance.rowx, rowx)
            self.assertEqual(provenance.colx, colx)
            self.assertGreaterEqual(provenance.record_offset, 0)
            self.assertTrue(provenance.record_name)
            self.assertTrue(provenance.display_source)
            self.assertTrue(provenance.storage)

    def test_displayed_values_are_unchanged(self):
        for (rowx, colx), provenance in self.sheet.provenance_map.items():
            self.assertEqual(
                provenance.value, self.plain_sheet.cell_value(rowx, colx))

    def test_rk_and_number_same_display_distinct_origin(self):
        rk = [p for p in self.sheet.provenance_map.values()
              if p.record_name == 'RK']
        numbers = [p for p in self.sheet.provenance_map.values()
                   if p.record_name == 'NUMBER']
        self.assertTrue(rk)
        self.assertTrue(numbers)
        rk_cell = rk[0]
        number_cell = numbers[0]
        self.assertEqual(rk_cell.record_code, XL_RK)
        self.assertEqual(rk_cell.display_source, DISPLAY_RK)
        self.assertEqual(number_cell.record_code, XL_NUMBER)
        self.assertEqual(number_cell.display_source, DISPLAY_NUMBER_DOUBLE)
        self.assertEqual(number_cell.storage, STORAGE_IEEE754_DOUBLE)
        # RK physically occupies four value bytes; NUMBER eight.
        self.assertEqual(len(rk_cell.raw), 4)
        self.assertEqual(len(number_cell.raw), 8)
        self.assertNotEqual(rk_cell.storage, number_cell.storage)
        self.assertNotEqual(rk_cell.record_offset, number_cell.record_offset)

    def test_raw_bytes_redecode_to_the_same_amount(self):
        for (rowx, colx), provenance in self.sheet.provenance_map.items():
            if provenance.ctype != XL_CELL_NUMBER:
                continue
            self.assertEqual(
                self.sheet.decode_cell_from_bytes(rowx, colx),
                provenance.value)

    def test_numeric_provenance_carries_cent_booking(self):
        numeric = [p for p in self.sheet.provenance_map.values()
                   if p.ctype == XL_CELL_NUMBER]
        self.assertTrue(numeric)
        for provenance in numeric:
            self.assertEqual(provenance.rounding_rule, ROUNDING_RULE)
            self.assertEqual(provenance.booked, bankers_round_2(provenance.value))
            self.assertEqual(provenance.half_cent,
                             is_exact_half_cent(provenance.value))
            self.assertTrue(abs(provenance.booked - Decimal(provenance.value))
                            <= Decimal('0.01'))

    def test_formula_cached_result_origin(self):
        formulas = [p for p in self.sheet.provenance_map.values()
                    if p.record_name == 'FORMULA']
        self.assertTrue(formulas)
        cached = formulas[0]
        self.assertEqual(cached.display_source, DISPLAY_FORMULA_CACHE)
        self.assertEqual(len(cached.raw), 8)


class TestMulrkAndBlankProvenance(TestCase):

    def test_mulrk_member_identity(self):
        book = xlrd.open_workbook(
            from_sample('namesdemo.xls'), provenance=True)
        members = []
        for sheet in book.sheets():
            members.extend(p for p in sheet.provenance_map.values()
                           if p.record_name == 'MULRK')
        self.assertTrue(members)
        first = members[0]
        self.assertEqual(first.display_source, DISPLAY_MULRK)
        self.assertEqual(first.member_index, 0)
        # The member offset points inside the shared MULRK record.
        self.assertGreater(first.member_offset, first.record_offset)
        self.assertEqual(len(first.raw), 4)
        self.assertEqual(unpack_RK(first.raw), first.value)

    def test_blank_records_are_unverified_and_not_filled(self):
        book = xlrd.open_workbook(
            from_sample('Formate.xls'), formatting_info=True, provenance=True)
        sheet = book.sheet_by_index(0)
        blanks = [p for p in sheet.provenance_map.values()
                  if not p.verified]
        self.assertTrue(blanks)
        for provenance in blanks:
            self.assertIn(provenance.record_name, ('BLANK', 'MULBLANK',
                                                    'NO_RECORD_EMPTY'))
            self.assertIsNone(provenance.booked)
            self.assertEqual(provenance.ctype, XL_CELL_BLANK)
            self.assertEqual(provenance.value, '')

    def test_empty_padding_is_unverified_without_inventing_value(self):
        book = xlrd.open_workbook(
            from_sample('xf_class.xls'), formatting_info=True, provenance=True)
        sheet = book.sheet_by_index(0)
        for rowx in range(sheet.nrows):
            for colx in range(sheet.ncols):
                provenance = sheet.cell_provenance(rowx, colx)
                if provenance.record_name == 'NO_RECORD_EMPTY':
                    self.assertFalse(provenance.verified)
                    self.assertEqual(provenance.ctype, XL_CELL_EMPTY)
                    self.assertEqual(provenance.value, '')
                    return
        self.fail("expected at least one empty padding cell")

    def test_provenance_requires_open_flag(self):
        book = xlrd.open_workbook(from_sample('profiles.xls'))
        sheet = book.sheet_by_index(0)
        with pytest.raises(xlrd.XLRDError):
            sheet.cell_provenance(0, 0)


class TestRkEncoding(TestCase):

    def test_twelve_thirty_rk_vs_double_origin(self):
        # RK scaled fixed-point encoding of 12.30: signed int 1230 in the
        # upper 30 bits with the two low flag bits set (flags == 3 means a
        # signed integer divided by 100).
        rk_bytes = struct.pack('<i', (1230 << 2) | 0x03)
        self.assertEqual(rk_storage_kind(rk_bytes[0]),
                         STORAGE_RK_SCALED_INTEGER)
        rk_value = unpack_RK(rk_bytes)
        double_bytes = struct.pack('<d', 12.30)
        double_value = struct.unpack('<d', double_bytes)[0]
        # Identical two-decimal display, physically different bytes.
        self.assertEqual(bankers_round_2(rk_value),
                         bankers_round_2(double_value))
        self.assertEqual(str(bankers_round_2(rk_value)), '12.30')
        self.assertNotEqual(rk_bytes, double_bytes[:4])
        self.assertEqual(len(rk_bytes), 4)
        self.assertEqual(len(double_bytes), 8)


class TestBankersRounding(TestCase):

    def test_exact_half_cents_round_to_even(self):
        self.assertEqual(bankers_round_2(0.125), Decimal('0.12'))
        self.assertEqual(bankers_round_2(0.375), Decimal('0.38'))
        self.assertTrue(is_exact_half_cent(0.125))
        self.assertTrue(is_exact_half_cent(0.375))

    def test_values_not_on_an_exact_half_cent(self):
        # 2.5 is exact at one decimal place, not a half-cent tie.
        self.assertEqual(bankers_round_2(2.5), Decimal('2.50'))
        self.assertFalse(is_exact_half_cent(2.5))
        # The binary float 0.005 is slightly above the exact half cent.
        self.assertFalse(is_exact_half_cent(0.005))
        self.assertEqual(bankers_round_2(12.30), Decimal('12.30'))


class _FakeSheet(object):
    def __init__(self, provenance_map, name='fake-ticket'):
        self.name = name
        self.provenance_map = provenance_map


def _numeric_provenance(rowx, booked, value=None, verified=True):
    booked = Decimal(booked)
    if value is None:
        value = float(booked)
    return CellProvenance(
        rowx, 0, XL_CELL_NUMBER, 0, value, XL_NUMBER, 1000 + rowx,
        STORAGE_IEEE754_DOUBLE, DISPLAY_NUMBER_DOUBLE,
        raw=struct.pack('<d', value), booked=booked, verified=verified)


class TestTicketBalancing(TestCase):

    def _map(self):
        return {
            (0, 0): _numeric_provenance(0, '1.11'),
            (1, 0): _numeric_provenance(1, '2.22'),
            (2, 0): _numeric_provenance(2, '3.33'),
        }

    def test_minimum_cost_posting_matches_signed_net(self):
        ticket = Ticket(
            _FakeSheet(self._map()), '6.67', amount_colx=0,
            rules={1: AdjustmentRule(1)}, name='T1')
        self.assertEqual(ticket.residual_cents(), 1)
        self.assertIsNone(ticket.conflict())
        result = ticket.solve()
        self.assertTrue(result.feasible)
        self.assertEqual(result.total_booked, Decimal('6.67'))
        self.assertEqual(result.total_cost, 1)
        adjusted = [line for line in result.lines if line.adjustment_used]
        self.assertEqual(len(adjusted), 1)
        self.assertEqual(adjusted[0].rowx, 1)
        self.assertEqual(adjusted[0].booked, Decimal('2.23'))
        # Every row keeps its original value and a cross-checkable journal.
        for entry in result.journal():
            self.assertEqual(Decimal(entry['original_decimal']),
                             entry['original_value'])
            self.assertEqual(entry['record_name'], 'NUMBER')
            self.assertTrue(entry['raw'])

    def test_history_keeps_each_posting_and_revert(self):
        ticket = Ticket(
            _FakeSheet(self._map()), '6.67', amount_colx=0,
            rules={1: AdjustmentRule(1)}, name='T1')
        ticket.solve()
        self.assertEqual(len(ticket.history), 1)
        reverted = ticket.revert()
        self.assertEqual(len(ticket.history), 2)
        self.assertEqual(reverted.total_booked, Decimal('6.66'))
        self.assertEqual(reverted.total_cost, 0)
        for line in reverted.lines:
            self.assertEqual(line.booked, line.base_booked)
            self.assertEqual(line.delta_cents, 0)

    def test_group_conflict_names_the_ticket(self):
        # Each row posts fine alone, but the group needs two cents while only
        # one physical cell is approved for a one-cent move.
        ticket = Ticket(
            _FakeSheet(self._map()), '6.68', amount_colx=0,
            rules={1: AdjustmentRule(1)}, name='CONFLICT-TICKET')
        self.assertEqual(ticket.residual_cents(), 2)
        self.assertFalse(ticket.can_balance())
        self.assertIn('CONFLICT-TICKET', ticket.conflict())
        with self.assertRaises(TicketConflictError) as ctx:
            ticket.solve()
        self.assertEqual(ctx.exception.ticket_name, 'CONFLICT-TICKET')
        self.assertEqual(ctx.exception.residual_cents, 2)
        self.assertEqual(ctx.exception.adjustable_count, 1)

    def test_adjustment_requires_verified_physical_cell(self):
        provenance_map = self._map()
        provenance_map[(3, 0)] = _numeric_provenance(
            3, '0.00', verified=False)
        with self.assertRaises(ValueError):
            Ticket(_FakeSheet(provenance_map), '6.67', amount_colx=0,
                   rules={3: AdjustmentRule(3)}, name='T3')

    def test_new_adjustment_only_touches_approved_rows(self):
        ticket = Ticket(
            _FakeSheet(self._map()), '6.67', amount_colx=0,
            rules={1: AdjustmentRule(1)}, name='T1')
        result = ticket.solve()
        for line in result.lines:
            if line.rowx != 1:
                self.assertEqual(line.delta_cents, 0)
                self.assertFalse(line.adjustment_used)
            self.assertEqual(line.booked, line.base_booked
                             + Decimal(line.delta_cents) * Decimal('0.01'))

    def test_two_cent_residual_uses_minimum_two_cells(self):
        # All three rows approved; a two-cent residual must move exactly two
        # cells by one cent each, never one cell by two cents.
        rules = {rowx: AdjustmentRule(rowx) for rowx in range(3)}
        ticket = Ticket(
            _FakeSheet(self._map()), '6.68', amount_colx=0,
            rules=rules, name='MIN-COST')
        self.assertEqual(ticket.residual_cents(), 2)
        result = ticket.solve()
        moved = [line for line in result.lines if line.adjustment_used]
        self.assertEqual(len(moved), 2)
        self.assertTrue(all(abs(line.delta_cents) == 1 for line in moved))
        self.assertEqual(result.total_cost, 2)
        self.assertEqual(result.total_booked, Decimal('6.68'))

    def test_history_snapshots_keep_actual_posted_values(self):
        ticket = Ticket(
            _FakeSheet(self._map()), '6.67', amount_colx=0,
            rules={1: AdjustmentRule(1)}, name='T1')
        first = ticket.solve()
        first_booked = [line.booked for line in first.lines]
        ticket.revert()
        # The first historical posting still shows the values actually
        # entered, even though the working lines have been reverted.
        self.assertEqual(
            [line.booked for line in ticket.history[0].lines],
            first_booked)
        self.assertEqual(
            [line.booked for line in ticket.history[1].lines],
            [line.base_booked for line in ticket.history[1].lines])

    def test_infeasible_solve_is_recorded_before_raising(self):
        ticket = Ticket(
            _FakeSheet(self._map()), '6.68', amount_colx=0,
            rules={1: AdjustmentRule(1)}, name='CONFLICT-TICKET')
        with pytest.raises(TicketConflictError):
            ticket.solve()
        self.assertEqual(len(ticket.history), 1)
        self.assertFalse(ticket.history[0].feasible)
        self.assertIn('CONFLICT-TICKET', ticket.history[0].conflict)


class TestSparseProjection(TestCase):

    def test_single_column_materialises_only_that_column(self):
        full = xlrd.open_workbook(
            from_sample('profiles.xls'), provenance=True)
        full_sheet = full.sheet_by_name('PROFILELEVELS')
        projected = xlrd.open_workbook(
            from_sample('profiles.xls'), provenance=True, columns=[3])
        sheet = projected.sheet_by_name('PROFILELEVELS')
        self.assertEqual(set(col for _, col in sheet.provenance_map), {3})
        self.assertLess(len(sheet.provenance_map),
                        len(full_sheet.provenance_map))
        for rowx in range(full_sheet.nrows):
            self.assertEqual(sheet.cell_value(rowx, 3),
                             full_sheet.cell_value(rowx, 3))

    def test_other_columns_remain_readable_as_empty(self):
        book = xlrd.open_workbook(
            from_sample('profiles.xls'), provenance=True, columns=[3])
        sheet = book.sheet_by_name('PROFILELEVELS')
        self.assertEqual(sheet.cell_type(0, 0), XL_CELL_EMPTY)
        self.assertEqual(sheet.cell_value(0, 0), '')
        non_target = sheet.cell_provenance(0, 0)
        self.assertFalse(non_target.verified)
        self.assertEqual(non_target.record_name, 'NO_RECORD_EMPTY')
        with pytest.raises(IndexError):
            sheet.cell_value(sheet.nrows + 50, 0)

    def test_bulk_accessors_cover_whole_grid_but_stay_sparse(self):
        full = xlrd.open_workbook(
            from_sample('profiles.xls'), provenance=True)
        full_sheet = full.sheet_by_name('PROFILELEVELS')
        book = xlrd.open_workbook(
            from_sample('profiles.xls'), provenance=True, columns=[3])
        sheet = book.sheet_by_name('PROFILELEVELS')
        # Row access spans the whole grid; only the target column carries data.
        row_values = sheet.row_values(1)
        self.assertEqual(len(row_values), full_sheet._dimncols)
        self.assertEqual(sum(1 for value in row_values if value != ''), 1)
        # A non-target column reads entirely as empty; the target column is
        # still identical to the fully loaded workbook.
        self.assertEqual(set(sheet.col_values(0)), {''})
        self.assertEqual(sheet.col_values(3), full_sheet.col_values(3))
        self.assertEqual(sheet.col_types(0),
                         [XL_CELL_EMPTY] * full_sheet.nrows)

    def test_subtotal_rows_are_fully_materialised(self):
        book = xlrd.open_workbook(
            from_sample('profiles.xls'), provenance=True,
            columns=[3], subtotal_rows=[14])
        sheet = book.sheet_by_name('PROFILELEVELS')
        subtotal_cols = set(col for rowx, col in sheet.provenance_map
                            if rowx == 14)
        self.assertGreater(len(subtotal_cols), 1)
        self.assertIn(3, subtotal_cols)
        # Ordinary rows outside the target column stay sparse.
        ordinary_cols = set(col for rowx, col in sheet.provenance_map
                            if rowx != 14)
        self.assertEqual(ordinary_cols, {3})


class TestTicketFromRealWorkbook(TestCase):

    def setUp(self):
        self.book = xlrd.open_workbook(
            from_sample('profiles.xls'), provenance=True)
        self.sheet = self.book.sheet_by_name('PROFILELEVELS')

    def _numeric_rows(self, colx):
        return sorted(
            rowx for (rowx, col), p in self.sheet.provenance_map.items()
            if col == colx and p.booked is not None)

    def test_balance_over_real_cells_and_history(self):
        colx = 3
        rows = self._numeric_rows(colx)[:4]
        base_total = sum(
            (self.sheet.cell_provenance(r, colx).booked for r in rows),
            Decimal('0'))
        target_net = base_total + Decimal('0.01')
        ticket = Ticket(
            self.sheet, target_net, amount_colx=colx, rows=rows,
            rules={rows[0]: AdjustmentRule(rows[0])}, name='REAL')
        self.assertEqual(ticket.residual_cents(), 1)
        result = ticket.solve()
        self.assertEqual(result.total_booked, target_net)
        self.assertEqual(result.total_cost, 1)
        # Historical postings remain queryable and are versioned.
        self.assertEqual(len(ticket.history), 1)
        self.assertEqual(ticket.history[0].sequence, 1)
        moved = [line for line in result.lines if line.adjustment_used]
        self.assertEqual([line.rowx for line in moved], [rows[0]])

    def test_text_rows_do_not_enter_money_balance(self):
        # Column 1 mixes a text header with numeric data; only numeric rows
        # can contribute to or constrain the signed net.
        colx = 1
        numeric_rows = self._numeric_rows(colx)
        self.assertTrue(numeric_rows)
        all_rows = sorted(set(key[0] for key in self.sheet.provenance_map
                              if key[1] == colx))
        self.assertGreater(len(all_rows), len(numeric_rows))
        base_total = sum(
            (self.sheet.cell_provenance(r, colx).booked for r in numeric_rows),
            Decimal('0'))
        ticket = Ticket(
            self.sheet, base_total, amount_colx=colx, rows=all_rows)
        self.assertEqual(ticket.residual_cents(), 0)
        result = ticket.solve()
        self.assertEqual(result.total_booked, base_total)
        self.assertEqual(result.total_cost, 0)

