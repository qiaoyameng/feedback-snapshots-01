# -*- coding: utf-8 -*-
"""Tests for :mod:`xlrd.inspection`."""

import json
from unittest import TestCase

from xlrd import inspection
from xlrd.inspection import (
    Conflict, InspectionLedger, PASS, FAIL, PENDING, UNKNOWN,
    Receipt, normalize_rgb, normalize_status, resolve_cell_fill,
)

from .helpers import from_sample


A_V1 = from_sample('generated/inspection_a_v1.xls')
B_V1 = from_sample('generated/inspection_b_v1.xls')


def make_ledger():
    ledger = InspectionLedger()
    ledger.add_rule_set(
        factory='A',
        version='v1',
        effective_from='2024-01-01',
        effective_to='2024-12-31',
        rules={
            'approved': {'rgb': (0, 128, 0), 'status': 'pass'},
            'rejected': {'rgb': (255, 0, 0), 'status': 'fail'},
            'remark': {'rgb': (255, 204, 0), 'role': 'note'},
        },
    )
    ledger.add_rule_set(
        factory='B',
        version='b1',
        effective_from='2024-01-01',
        rules={
            'rejected': {'rgb': (0, 0, 255), 'status': 'fail'},
            'approved': {'rgb': (255, 255, 0), 'status': 'pass'},
        },
    )
    return ledger


def make_v2_ledger():
    ledger = make_ledger()
    ledger.add_rule_set(
        factory='A',
        version='v2',
        effective_from='2025-01-01',
        rules={
            # The colour formerly used for "approved" is now a note colour.
            'remark': {'rgb': (0, 128, 0), 'role': 'note'},
            'rejected': {'rgb': (255, 0, 0), 'status': 'fail'},
            'remark_yellow': {'rgb': (255, 204, 0), 'role': 'note'},
        },
    )
    return ledger


class TestNormalisation(TestCase):

    def test_status_aliases(self):
        self.assertEqual(normalize_status(u'通过'), PASS)
        self.assertEqual(normalize_status(u'不通过'), FAIL)
        self.assertEqual(normalize_status(u'待核'), PENDING)
        self.assertEqual(normalize_status(u'未知'), UNKNOWN)
        self.assertEqual(normalize_status('PASS'), PASS)
        self.assertEqual(normalize_status('FAILED'), FAIL)
        self.assertEqual(normalize_status(u'结论: 合格'), PASS)
        self.assertIsNone(normalize_status('some other text'))

    def test_rgb_forms(self):
        self.assertEqual(normalize_rgb('#00FF00'), (0, 255, 0))
        self.assertEqual(normalize_rgb('rgb(255, 0, 0)'), (255, 0, 0))
        self.assertEqual(normalize_rgb((0, 0, 255)), (0, 0, 255))
        self.assertEqual(normalize_rgb(u'红色'), (255, 0, 0))
        self.assertIsNone(normalize_rgb('not a colour'))

    def test_rules_as_bare_colours_or_status_keys(self):
        from xlrd.inspection import RuleSet
        rule_set = RuleSet(factory='A', rules={'pass': '#00FF00',
                                               'fail': (255, 0, 0)})
        self.assertEqual(rule_set.match(rgb=(0, 255, 0)).status, PASS)
        self.assertEqual(rule_set.match(rgb=(255, 0, 0)).status, FAIL)

    def test_column_pairing(self):
        ledger = make_ledger()
        ledger.ingest_workbook(
            A_V1, factory='A', work_order='COLS', observed_at='2024-06-01',
            status_columns=[0], fill_columns=[1],
            pair_by_row=False,
        )
        # With column-based pairing, the written status in A is paired with
        # the fill in B on the same row.
        conclusion = ledger.latest_conclusion('A', 'COLS', cellname='B2')
        self.assertEqual(conclusion.explicit_status, PASS)
        self.assertEqual(conclusion.formal_status, PASS)
        self.assertEqual(conclusion.status, PASS)


class TestWorkbookResolution(TestCase):

    def test_same_palette_index_different_rgb(self):
        import xlrd
        book_a = xlrd.open_workbook(A_V1, formatting_info=True)
        book_b = xlrd.open_workbook(B_V1, formatting_info=True)
        sheet_a = book_a.sheet_by_index(0)
        sheet_b = book_b.sheet_by_index(0)
        fill_a = resolve_cell_fill(book_a, sheet_a, 1, 1)
        fill_b = resolve_cell_fill(book_b, sheet_b, 1, 1)
        self.assertEqual(fill_a.palette_index, 11)
        self.assertEqual(fill_b.palette_index, 11)
        self.assertEqual(fill_a.rgb, (0, 128, 0))
        self.assertEqual(fill_b.rgb, (255, 255, 0))

    def test_cell_address_and_xf(self):
        import xlrd
        book = xlrd.open_workbook(A_V1, formatting_info=True)
        sheet = book.sheet_by_index(0)
        fill = resolve_cell_fill(book, sheet, 1, 1)
        self.assertEqual(fill.cellname, 'B2')
        self.assertEqual(fill.xf_index, 17)
        self.assertEqual(fill.fill_pattern, 1)
        self.assertEqual(sheet.cell_fill(1, 1).rgb, fill.rgb)


class TestLedger(TestCase):

    def setUp(self):
        self.ledger = make_ledger()
        self.ledger.ingest_workbook(
            A_V1, factory='A', work_order='WO-1', observed_at='2024-06-01',
            status_columns=[0],
        )

    def test_conclusion_provenance(self):
        conclusion = self.ledger.latest_conclusion(
            'A', 'WO-1', sheet='Orders', cellname='B2')
        self.assertEqual(conclusion.status, PASS)
        self.assertEqual(conclusion.explicit_status, PASS)
        self.assertEqual(conclusion.formal_status, PASS)
        self.assertEqual(conclusion.rgb, (0, 128, 0))
        self.assertEqual(conclusion.palette_index, 11)
        self.assertEqual(conclusion.sheet, 'Orders')
        self.assertEqual(conclusion.cellname, 'B2')
        self.assertTrue(conclusion.workbook_digest)
        self.assertEqual(conclusion.rule_set_version, 'v1')
        self.assertEqual(conclusion.official['rgb'], [0, 128, 0])

    def test_conflict_keeps_both_readings(self):
        self.ledger.add_rule_set(
            factory='C', version='bad', effective_from='2024-01-01',
            rules={'rejected': {'rgb': (0, 128, 0), 'status': 'fail'},
                   'approved': {'rgb': (255, 0, 0), 'status': 'pass'},
                   'note': {'rgb': (255, 204, 0), 'role': 'note'}},
        )
        self.ledger.ingest_workbook(
            A_V1, factory='C', work_order='WO-C', observed_at='2024-06-01',
            status_columns=[0],
        )
        conclusion = self.ledger.latest_conclusion(
            'C', 'WO-C', sheet='Orders', cellname='B2')
        self.assertEqual(conclusion.status, PENDING)
        self.assertEqual(conclusion.explicit_status, PASS)
        self.assertEqual(conclusion.formal_status, FAIL)
        conflicts = self.ledger.conflicts('C', 'WO-C')
        self.assertEqual(len(conflicts), 2)
        by_cell = dict((c.cellname, c) for c in conflicts)
        self.assertEqual(by_cell['B2'].explicit_status, PASS)
        self.assertEqual(by_cell['B2'].formal_status, FAIL)
        self.assertEqual(by_cell['A3'].explicit_status, FAIL)
        self.assertEqual(by_cell['A3'].formal_status, PASS)
        self.assertEqual(by_cell['B2'].status, PENDING)

    def test_decorative_blank_stays_unknown(self):
        conclusion = self.ledger.latest_conclusion(
            'A', 'WO-1', sheet='Orders', cellname='A6')
        self.assertEqual(conclusion.status, UNKNOWN)
        self.assertEqual(conclusion.role, inspection.ROLE_NOTE)
        self.assertIsNone(conclusion.explicit_status)
        self.assertEqual(conclusion.rgb, (255, 204, 0))
        self.assertEqual(self.ledger.conflicts('A', 'WO-1'), [])

    def test_formal_blank_is_a_result(self):
        conclusion = self.ledger.latest_conclusion(
            'A', 'WO-1', sheet='Orders', cellname='A5')
        self.assertEqual(conclusion.status, FAIL)
        self.assertEqual(conclusion.rgb, (255, 0, 0))

    def test_summary(self):
        summary = self.ledger.summary('A', 'WO-1')
        self.assertEqual(summary['pass'], 1)
        self.assertEqual(summary['fail'], 3)
        self.assertEqual(summary['unknown'], 1)
        self.assertEqual(summary['pending'], 0)

    def test_old_order_uses_old_rules_after_new_revision(self):
        ledger = make_v2_ledger()
        # New rule set is registered first, old order is back-filled later.
        ledger.ingest_workbook(
            A_V1, factory='A', work_order='NEW', observed_at='2025-02-01',
            status_columns=[0],
        )
        ledger.ingest_workbook(
            A_V1, factory='A', work_order='OLD', observed_at='2024-06-01',
            status_columns=[0],
        )
        old = ledger.latest_conclusion('A', 'OLD', sheet='Orders', cellname='B2')
        new = ledger.latest_conclusion('A', 'NEW', sheet='Orders', cellname='B2')
        self.assertEqual(old.status, PASS)
        self.assertEqual(old.rule_set_version, 'v1')
        self.assertEqual(new.status, UNKNOWN)
        self.assertEqual(new.rule_set_version, 'v2')
        self.assertEqual(new.role, inspection.ROLE_NOTE)

    def test_same_named_work_order_other_factory_is_independent(self):
        other = make_ledger()
        other.ingest_workbook(
            A_V1, factory='A', work_order='WO-1', observed_at='2024-06-01',
            status_columns=[0],
        )
        other.ingest_workbook(
            B_V1, factory='B', work_order='WO-1', observed_at='2024-06-01',
            status_columns=[0],
        )
        a_result = other.latest_conclusion('A', 'WO-1', cellname='B2')
        b_result = other.latest_conclusion('B', 'WO-1', cellname='B2')
        self.assertEqual(a_result.rgb, (0, 128, 0))
        self.assertEqual(a_result.status, PASS)
        self.assertEqual(b_result.rgb, (255, 255, 0))
        self.assertEqual(b_result.status, PASS)
        # B3 in B's workbook uses index 10 = blue, which is B's fail colour.
        b_fail = other.latest_conclusion('B', 'WO-1', cellname='A3')
        self.assertEqual(b_fail.rgb, (0, 0, 255))
        self.assertEqual(b_fail.status, FAIL)
        # A's workbook B3 is red under A's red=fail rule.
        a_fail = other.latest_conclusion('A', 'WO-1', cellname='B3')
        self.assertEqual(a_fail.rgb, (255, 0, 0))
        self.assertEqual(a_fail.status, FAIL)

    def test_import_order_does_not_change_results(self):
        first = make_ledger()
        second = make_ledger()
        jobs = [
            ('A', A_V1, 'WO-1', '2024-06-01'),
            ('A', A_V1, 'WO-2', '2024-07-01'),
            ('B', B_V1, 'WO-1', '2024-06-01'),
        ]
        for factory, path, order, date in jobs:
            first.ingest_workbook(path, factory=factory, work_order=order,
                                  observed_at=date, status_columns=[0])
        for factory, path, order, date in reversed(jobs):
            second.ingest_workbook(path, factory=factory, work_order=order,
                                   observed_at=date, status_columns=[0])
        self.assertEqual(
            [c.as_dict() for c in first.latest_conclusions()],
            [c.as_dict() for c in second.latest_conclusions()],
        )
        self.assertEqual(
            [c.as_dict() for c in first.conflicts()],
            [c.as_dict() for c in second.conflicts()],
        )

    def test_receipt_reopens_after_new_import(self):
        receipt = self.ledger.issue_receipt('A', 'WO-1')
        self.assertIsInstance(receipt, Receipt)
        self.assertEqual(len(receipt.conclusions), 5)
        original = [c.as_dict() for c in receipt.conclusions]
        reopened = self.ledger.open_receipt(receipt.to_json())
        self.assertEqual([c.as_dict() for c in reopened.conclusions], original)
        # A newer snapshot does not rewrite the historical receipt.
        self.ledger.ingest_workbook(
            A_V1, factory='A', work_order='WO-1', observed_at='2024-07-01',
            status_columns=[0],
        )
        reopened_again = self.ledger.open_receipt(receipt.receipt_id)
        self.assertEqual([c.as_dict() for c in reopened_again.conclusions], original)
        self.assertEqual(
            self.ledger.latest_snapshot('A', 'WO-1').observed_at,
            '2024-07-01T00:00:00',
        )
        # The receipt's own factory/order still resolves to the same cells.
        self.assertEqual(reopened_again.factory, 'A')
        self.assertEqual(reopened_again.work_order, 'WO-1')

    def test_receipt_conflicts_are_preserved(self):
        ledger = make_ledger()
        ledger.add_rule_set(
            factory='C', version='bad', effective_from='2024-01-01',
            rules={'rejected': {'rgb': (0, 128, 0), 'status': 'fail'},
                   'approved': {'rgb': (255, 0, 0), 'status': 'pass'},
                   'note': {'rgb': (255, 204, 0), 'role': 'note'}},
        )
        ledger.ingest_workbook(
            A_V1, factory='C', work_order='WO-C', observed_at='2024-06-01',
            status_columns=[0],
        )
        receipt = ledger.issue_receipt('C', 'WO-C')
        self.assertEqual(len(receipt.conflicts), 2)
        reopened = ledger.open_receipt(json.loads(receipt.to_json()))
        self.assertEqual(len(reopened.conflicts), 2)
        self.assertEqual(
            sorted(c.cellname for c in reopened.conflicts), ['A3', 'B2'])

    def test_historical_conflict_is_listed_in_snapshot(self):
        ledger = make_ledger()
        ledger.add_rule_set(
            factory='C', version='bad', effective_from='2024-01-01',
            rules={'rejected': {'rgb': (0, 128, 0), 'status': 'fail'},
                   'approved': {'rgb': (255, 0, 0), 'status': 'pass'},
                   'note': {'rgb': (255, 204, 0), 'role': 'note'}},
        )
        ledger.ingest_workbook(
            A_V1, factory='C', work_order='WO-C', observed_at='2024-06-01',
            status_columns=[0],
        )
        # A later snapshot under a corrected rule set has no conflicts, but
        # the historical conflicts remain available for audit.
        ledger.add_rule_set(
            factory='C', version='good', effective_from='2024-07-01',
            rules={'rejected': {'rgb': (255, 0, 0), 'status': 'fail'},
                   'approved': {'rgb': (0, 128, 0), 'status': 'pass'},
                   'note': {'rgb': (255, 204, 0), 'role': 'note'}},
        )
        ledger.ingest_workbook(
            A_V1, factory='C', work_order='WO-C', observed_at='2024-07-01',
            status_columns=[0],
        )
        self.assertEqual(ledger.conflicts('C', 'WO-C'), [])
        self.assertEqual(len(ledger.all_conflicts('C', 'WO-C')), 2)


class TestPersistence(TestCase):

    def test_ledger_round_trips(self):
        ledger = make_ledger()
        ledger.ingest_workbook(
            A_V1, factory='A', work_order='WO-1', observed_at='2024-06-01',
            status_columns=[0],
        )
        receipt = ledger.issue_receipt('A', 'WO-1')
        restored = InspectionLedger.from_json(ledger.to_json())
        self.assertEqual(
            [c.as_dict() for c in ledger.latest_conclusions()],
            [c.as_dict() for c in restored.latest_conclusions()],
        )
        self.assertEqual(
            [c.as_dict() for c in restored.open_receipt(receipt.receipt_id).conclusions],
            [c.as_dict() for c in receipt.conclusions],
        )


class TestPublicModule(TestCase):

    def test_module_exports(self):
        self.assertTrue(hasattr(inspection, 'InspectionLedger'))
        self.assertTrue(hasattr(inspection, 'RuleSet'))
        self.assertTrue(hasattr(inspection, 'Conclusion'))
        self.assertTrue(hasattr(inspection, 'Receipt'))
        self.assertTrue(hasattr(inspection, 'resolve_cell_fill'))
