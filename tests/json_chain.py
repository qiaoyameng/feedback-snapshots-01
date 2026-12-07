from peewee import JSONField

from .base import ModelTestCase
from .base import TestModel
from .base import new_connection

from json_chain import APPLIED
from json_chain import MISSING
from json_chain import NULL
from json_chain import NUMBER
from json_chain import OP_DELETE
from json_chain import OP_SET
from json_chain import PENDING
from json_chain import STRING
from json_chain import LegacyRow
from json_chain import apply_receipt
from json_chain import export_rows


class StepRecord(TestModel):
    params = JSONField()


class TestLegacyRowChain(ModelTestCase):
    requires = [StepRecord]

    # Fixture helpers: they only compose the calls under test and produce
    # inputs. The chain itself performs the real JSONField queries and
    # partial updates.

    def seed(self, arrays):
        return [StepRecord.create(params=list(array)).id
                for array in arrays]

    def export(self, records, indexes):
        rows = []
        for record in records:
            rows.extend(export_rows(StepRecord, StepRecord.params,
                                    record, indexes))
        return rows

    def apply(self, exported, receipts):
        return dict(
            (record, apply_receipt(
                StepRecord, StepRecord.params, record,
                [row for row in exported if row.record == record], ops))
            for record, ops in receipts.items())

    def read_back(self, record):
        return StepRecord.get_by_id(record).params

    def text_at(self, record, index):
        return (StepRecord
                .select(StepRecord.params[index].as_text())
                .where(StepRecord.id == record)
                .scalar())

    def test_export_receipt_roundtrip(self):
        rec1, rec2, rec3, rec4 = self.seed([
            [1, None, 0], [1], [1, '0'], [1, 0]])

        # First export: the rows for original indexes 1 and 2.
        first_export = self.export([rec1, rec2, rec3, rec4], [1, 2])
        self.assertEqual(first_export, [
            LegacyRow(rec1, 1, NULL, None),
            LegacyRow(rec1, 2, NUMBER, 0),
            LegacyRow(rec2, 1, MISSING, None),
            LegacyRow(rec2, 2, MISSING, None),
            LegacyRow(rec3, 1, STRING, '0'),
            LegacyRow(rec3, 2, MISSING, None),
            LegacyRow(rec4, 1, NUMBER, 0),
            LegacyRow(rec4, 2, MISSING, None)])

        # The SQL text display cannot tell the string '0' from the number
        # 0 (SQLite even returns the loose SQL value here), so the chain
        # compares real JSON types instead of scalar displays.
        self.assertEqual(str(self.text_at(rec3, 1)), '0')
        self.assertEqual(str(self.text_at(rec4, 1)), '0')

        # The review side walks the rows in reverse and asks to edit only
        # record 1's original index 2 and record 3's original index 1.
        edits = {(rec1, 2): (OP_SET, 7), (rec3, 1): (OP_SET, 0)}
        receipts = {}
        for row in reversed(first_export):
            edit = edits.get((row.record, row.index))
            if edit is not None:
                operation, scalar = edit
                receipts.setdefault(row.record, []).append(
                    (row.index, operation, scalar))
        self.assertEqual(receipts, {
            rec3: [(1, OP_SET, 0)],
            rec1: [(2, OP_SET, 7)]})

        # While the receipt is in flight, another connection appends a real
        # JSON null at the tail of record 2's array.
        db2 = new_connection()
        db2.connect()
        self.addCleanup(db2.close)
        with db2.bind_ctx([StepRecord], False, False):
            (StepRecord
             .update({StepRecord.params: StepRecord.params.append(None)})
             .where(StepRecord.id == rec2)
             .execute())

        # Round 1 applies cleanly; record 2 is not part of the receipt.
        self.assertEqual(self.apply(first_export, receipts),
                         {rec3: APPLIED, rec1: APPLIED})

        # The old receipt's "missing" at record 2 index 1 must not undo the
        # concurrently appended null, and no other member of any array was
        # rewritten.
        self.assertEqual(self.read_back(rec1), [1, None, 7])
        self.assertEqual(self.read_back(rec2), [1, None])
        self.assertEqual(self.read_back(rec3), [1, 0])
        self.assertEqual(self.read_back(rec4), [1, 0])
        self.assertEqual(self.export([rec2], [1, 2]), [
            LegacyRow(rec2, 1, NULL, None),
            LegacyRow(rec2, 2, MISSING, None)])

        # Round 2: record 1's receipt deletes index 1 first, so the edit at
        # old index 2 may no longer point at the original member - the
        # record goes back to pending. Record 3 updates normally.
        second_export = self.export([rec1, rec3], [1, 2])
        statuses = self.apply(second_export, {
            rec1: [(1, OP_DELETE, None), (2, OP_SET, 9)],
            rec3: [(1, OP_SET, 5)]})
        self.assertEqual(statuses, {rec1: PENDING, rec3: APPLIED})

        # The pending record was rolled back entirely - its delete did not
        # commit either.
        self.assertEqual(self.read_back(rec1), [1, None, 7])
        self.assertEqual(self.read_back(rec3), [1, 5])

        # Cross-check the second connection against the first export: real
        # JSON types and source indexes, in the order updates were applied.
        expected = dict(((row.record, row.index), row)
                        for row in first_export)
        for record, index, category, scalar in (
                (rec1, 2, NUMBER, 7),  # Round 1.
                (rec3, 1, NUMBER, 0),  # Round 1.
                (rec2, 1, NULL, None),  # Concurrent append survives.
                (rec3, 1, NUMBER, 5)):  # Round 2 (record 1 stayed pending).
            expected[(record, index)] = LegacyRow(record, index, category,
                                                  scalar)
        with db2.bind_ctx([StepRecord], False, False):
            final_rows = self.export([rec1, rec2, rec3, rec4], [1, 2])
        self.assertEqual(final_rows,
                         [expected[(record, index)]
                          for record in (rec1, rec2, rec3, rec4)
                          for index in (1, 2)])

    def test_edge_values_via_sql_and_model(self):
        rec_empty, rec_null, rec_str, rec_num = self.seed(
            [[], [None], ['0'], [0]])

        # Real SQL queries through the chain.
        self.assertEqual(self.export([rec_empty], [0]),
                         [LegacyRow(rec_empty, 0, MISSING, None)])
        self.assertEqual(self.export([rec_null], [0]),
                         [LegacyRow(rec_null, 0, NULL, None)])
        self.assertEqual(self.export([rec_str], [0]),
                         [LegacyRow(rec_str, 0, STRING, '0')])
        self.assertEqual(self.export([rec_num], [0]),
                         [LegacyRow(rec_num, 0, NUMBER, 0)])

        # The empty array has a real length of zero.
        length = (StepRecord
                  .select(StepRecord.params.length())
                  .where(StepRecord.id == rec_empty)
                  .scalar())
        self.assertEqual(length, 0)

        # Text display collapses the string '0' and the number 0.
        self.assertEqual(str(self.text_at(rec_str, 0)), '0')
        self.assertEqual(str(self.text_at(rec_num, 0)), '0')

        # Model read-back keeps the JSON types apart.
        self.assertEqual(self.read_back(rec_empty), [])
        self.assertIsNone(self.read_back(rec_null)[0])
        value = self.read_back(rec_str)[0]
        self.assertIs(type(value), str)
        self.assertEqual(value, '0')
        value = self.read_back(rec_num)[0]
        self.assertIs(type(value), int)
        self.assertEqual(value, 0)

    def test_delete_member_shifts_later_indexes(self):
        (record,) = self.seed([[1, None, 0]])
        exported = self.export([record], [1])
        status = apply_receipt(StepRecord, StepRecord.params, record,
                               exported, [(1, OP_DELETE, None)])
        self.assertEqual(status, APPLIED)
        self.assertEqual(self.read_back(record), [1, 0])
        # The member that sat at index 2 moved up to index 1.
        self.assertEqual(self.export([record], [1, 2]), [
            LegacyRow(record, 1, NUMBER, 0),
            LegacyRow(record, 2, MISSING, None)])

    def test_unselected_key_is_not_touched(self):
        (record,) = self.seed([[1, 2, 3]])
        exported = self.export([record], [1])
        status = apply_receipt(StepRecord, StepRecord.params, record,
                               exported, [(2, OP_SET, 99)])
        self.assertEqual(status, APPLIED)
        self.assertEqual(self.read_back(record), [1, 2, 3])

    def test_missing_row_does_not_delete_filled_slot(self):
        (record,) = self.seed([[1]])
        exported = self.export([record], [1])
        self.assertEqual(exported, [LegacyRow(record, 1, MISSING, None)])

        # Another writer fills the previously-missing slot with a real
        # JSON null before the receipt comes back.
        (StepRecord
         .update({StepRecord.params: StepRecord.params.append(None)})
         .where(StepRecord.id == record)
         .execute())

        # The stale "missing" row cannot be used to remove the new member.
        status = apply_receipt(StepRecord, StepRecord.params, record,
                               exported, [(1, OP_DELETE, None)])
        self.assertEqual(status, PENDING)
        self.assertEqual(self.read_back(record), [1, None])
        self.assertEqual(self.export([record], [1]),
                         [LegacyRow(record, 1, NULL, None)])
