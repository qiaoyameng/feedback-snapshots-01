import os
import tempfile
import threading
import unittest

from nightshift.model import EditionSlot
from nightshift.model import EditionUnreadable
from nightshift.model import RECEIPT_SUBJOB
from nightshift.model import RECEIPT_SUBJOB_REUSED
from nightshift.model import TRIGGER_MANUAL
from nightshift.model import TRIGGER_SCHEDULED
from nightshift.service import NightshiftService
from nightshift.store import NightshiftStore


DAY = '2026-12-12'


def east_records():
    return [
        {'line': 1, 'quantity': 3, 'code': 'E-1'},
        {'line': 2, 'quantity': 4, 'code': 'E-2'},
    ]


def west_records():
    return [
        {'line': 1, 'quantity': 5, 'code': 'W-1'},
    ]


class NightshiftTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, 'nightshift.sqlite')
        self.store = NightshiftStore(self.path)
        self.service = NightshiftService(self.store)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def define_day(self, east_edition='E-OLD', west_edition='W-1',
                   east_input='east-old-in', west_input='west-in',
                   parent_id='P-OLD', complete_east=True,
                   complete_west=True, east_exists=True, west_exists=True):
        if east_exists:
            self.service.register_edition(
                east_edition, DAY, 'east', east_input, east_records(),
                complete=complete_east)
        if west_exists:
            self.service.register_edition(
                west_edition, DAY, 'west', west_input, west_records(),
                complete=complete_west)
        self.service.define_parent(
            parent_id, DAY, parent_id,
            [EditionSlot('east', east_edition, east_input),
             EditionSlot('west', west_edition, west_input)])


class TestSubjobReuse(NightshiftTestCase):
    def test_second_trigger_reuses_verified_result(self):
        self.define_day()
        first = self.service.execute(DAY, TRIGGER_SCHEDULED, 'P-OLD')
        self.assertTrue(first.published)
        self.assertEqual(len(self.store.subjobs_for(DAY)), 2)

        second = self.service.execute(DAY, TRIGGER_MANUAL, 'P-OLD')
        self.assertTrue(second.reused)
        # No new subjob rows: both areas adopted the existing accurate result.
        self.assertEqual(len(self.store.subjobs_for(DAY)), 2)
        receipts = self.store.subjob_receipts_for(second.run.run_id)
        self.assertEqual({r['kind'] for r in receipts},
                         {RECEIPT_SUBJOB_REUSED})
        self.assertTrue(all(r['reused'] and not r['reader_called']
                            for r in receipts))

    def test_new_east_edition_reuses_west_only(self):
        self.define_day()
        first = self.service.execute(DAY, TRIGGER_SCHEDULED, 'P-OLD')
        old_subjobs = {s.area: s.subjob_id for s in self.store.subjobs_for(DAY)}

        # The manual re-run received a new East comparison table.  It must use
        # the new East edition, while the unaffected West subjob (same input)
        # is reused.  The parent table is new, so it is published, not reused.
        self.service.register_edition('E-NEW', DAY, 'east', 'east-new-in',
                                      east_records())
        self.service.define_parent(
            'P-NEW', DAY, 'P-NEW',
            [EditionSlot('east', 'E-NEW', 'east-new-in'),
             EditionSlot('west', 'W-1', 'west-in')])
        result = self.service.execute(DAY, TRIGGER_MANUAL, 'P-NEW')
        self.assertTrue(result.published)
        self.assertNotEqual(result.publication.publication_id,
                            first.publication.publication_id)
        east_subjob = result.areas['east'].subjob
        west_subjob = result.areas['west'].subjob
        self.assertEqual(east_subjob.edition_id, 'E-NEW')
        self.assertNotEqual(east_subjob.subjob_id, old_subjobs['east'])
        self.assertEqual(west_subjob.subjob_id, old_subjobs['west'])
        self.assertTrue(result.areas['west'].reused)
        self.assertFalse(result.areas['east'].reused)

    def test_unreadable_east_does_not_block_west(self):
        self.define_day()
        self.store.define_edition(
            'E-BROKEN', DAY, 'east', 'east-broken-in', None, complete=False)
        self.service.define_parent(
            'P-BROKEN', DAY, 'P-BROKEN',
            [EditionSlot('east', 'E-BROKEN', 'east-broken-in'),
             EditionSlot('west', 'W-1', 'west-in')])
        result = self.service.execute(DAY, TRIGGER_MANUAL, 'P-BROKEN')
        self.assertTrue(result.blocked)
        self.assertEqual(result.missing_areas, ['east'])
        # West was still resolved and verified.
        self.assertTrue(result.areas['west'].ok)
        self.assertFalse(result.areas['east'].ok)
        self.assertEqual(self.store.current_publication(DAY), None)

    def test_unreadable_does_not_touch_previously_published_table(self):
        self.define_day()
        published = self.service.execute(DAY, TRIGGER_SCHEDULED, 'P-OLD')
        self.assertTrue(published.published)

        self.store.define_edition(
            'E-BROKEN', DAY, 'east', 'east-broken-in', None, complete=False)
        self.service.define_parent(
            'P-BROKEN', DAY, 'P-BROKEN',
            [EditionSlot('east', 'E-BROKEN', 'east-broken-in'),
             EditionSlot('west', 'W-1', 'west-in')])
        blocked = self.service.execute(DAY, TRIGGER_MANUAL, 'P-BROKEN')
        self.assertTrue(blocked.blocked)

        # The old report is still the current one and is byte-for-byte the
        # same object that was published before the blocked run.
        current = self.store.current_publication(DAY)
        self.assertEqual(current.publication_id,
                         published.publication.publication_id)
        self.assertEqual(len(self.service.old_reports(DAY)), 1)


class TestPublishOnce(NightshiftTestCase):
    def test_scheduled_fetches_new_east_before_manual_starts(self):
        # Day 1: the old table is already published.
        self.define_day()
        self.service.execute(DAY, TRIGGER_SCHEDULED, 'P-OLD')

        # Day 2, new East table.  The scheduled path fetches the new East
        # subjob before the manual re-run begins.
        self.service.register_edition('E-NEW', DAY, 'east', 'east-new-in',
                                      east_records())
        self.service.define_parent(
            'P-NEW', DAY, 'P-NEW',
            [EditionSlot('east', 'E-NEW', 'east-new-in'),
             EditionSlot('west', 'W-1', 'west-in')])
        scheduled = self.service.execute(DAY, TRIGGER_SCHEDULED, 'P-NEW')
        manual = self.service.execute(DAY, TRIGGER_MANUAL, 'P-NEW')

        self.assertTrue(scheduled.published)
        self.assertTrue(manual.reused)
        self.assertEqual(scheduled.publication.publication_id,
                         manual.publication.publication_id)
        # Both triggers can see the new East subjob; only the first ran it.
        self.assertFalse(scheduled.areas['east'].reused)
        self.assertTrue(manual.areas['east'].reused)
        self.assertEqual(scheduled.areas['east'].subjob.subjob_id,
                         manual.areas['east'].subjob.subjob_id)
        # v1 fetched both areas; v2 fetched only the new East and reused v1's
        # West, for three subjob rows in total.
        self.assertEqual(len(self.store.subjobs_for(DAY)), 3)

    def test_duplicate_run_id_is_rejected(self):
        self.define_day()
        self.service.execute(DAY, TRIGGER_SCHEDULED, 'P-OLD',
                             run_id='RUN-EXPLICIT')
        with self.assertRaises(ValueError):
            self.service.execute(DAY, TRIGGER_MANUAL, 'P-OLD',
                                 run_id='RUN-EXPLICIT')
        self.assertEqual([run.run_id for run in self.store.runs_for(DAY)],
                         ['RUN-EXPLICIT'])

    def test_two_triggers_publish_once(self):
        self.define_day()
        first = self.service.execute(DAY, TRIGGER_SCHEDULED, 'P-OLD')
        second = self.service.execute(DAY, TRIGGER_MANUAL, 'P-OLD')

        self.assertTrue(first.published)
        self.assertTrue(second.reused)
        self.assertEqual(first.publication.publication_id,
                         second.publication.publication_id)
        rows = self.store.conn.execute(
            'select count(*) from publications where day = ?',
            (DAY,)).fetchone()[0]
        self.assertEqual(rows, 1)

    def test_both_triggers_see_receipts(self):
        self.define_day()
        first = self.service.execute(DAY, TRIGGER_SCHEDULED, 'P-OLD')
        second = self.service.execute(DAY, TRIGGER_MANUAL, 'P-OLD')
        self.assertTrue(first.to_dict()['publish_receipt']['receipt_id'])
        self.assertTrue(second.to_dict()['publish_receipt']['receipt_id'])
        self.assertNotEqual(
            first.to_dict()['publish_receipt']['receipt_id'],
            second.to_dict()['publish_receipt']['receipt_id'])

    def test_racing_triggers_publish_once(self):
        self.define_day()
        barrier = threading.Barrier(2)
        results = []
        errors = []

        def run(trigger):
            try:
                barrier.wait()
                results.append(
                    self.service.execute(DAY, trigger, 'P-OLD'))
            except Exception as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=run, args=(TRIGGER_SCHEDULED,)),
                   threading.Thread(target=run, args=(TRIGGER_MANUAL,))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertEqual(sorted([r.published for r in results]),
                         [False, True])
        self.assertEqual(len({r.publication.publication_id
                              for r in results}), 1)
        rows = self.store.conn.execute(
            'select count(*) from publications where day = ?',
            (DAY,)).fetchone()[0]
        self.assertEqual(rows, 1)


class TestRestartAudit(NightshiftTestCase):
    def test_rerun_receipt_after_reopen(self):
        self.define_day()
        first = self.service.execute(DAY, TRIGGER_SCHEDULED, 'P-OLD')
        second = self.service.execute(DAY, TRIGGER_MANUAL, 'P-OLD')

        # Simulate a restart: drop the connection and open a new store.
        self.store.close()
        reopened = NightshiftStore(self.path)
        service = NightshiftService(reopened)
        try:
            audit = service.rerun_receipt(DAY)
            self.assertIsNotNone(audit)
            self.assertEqual(audit['published_by_run'], first.run.run_id)
            self.assertEqual(audit['published_by_trigger'],
                             TRIGGER_SCHEDULED)
            self.assertEqual(audit['publication']['publication_id'],
                             first.publication.publication_id)

            by_trigger = {item['trigger']: item
                          for item in audit['triggers']}
            self.assertTrue(
                by_trigger[TRIGGER_SCHEDULED]['published_by_this_run'])
            self.assertFalse(
                by_trigger[TRIGGER_SCHEDULED]['reused_same_publication'])
            self.assertTrue(
                by_trigger[TRIGGER_MANUAL]['reused_same_publication'])
            self.assertFalse(
                by_trigger[TRIGGER_MANUAL]['published_by_this_run'])
            for item in audit['triggers']:
                self.assertEqual(item['publication_id'],
                                 first.publication.publication_id)
                self.assertTrue(item['subjobs'])
        finally:
            reopened.close()

    def test_audit_names_adopted_subartifacts(self):
        self.define_day()
        self.service.execute(DAY, TRIGGER_SCHEDULED, 'P-OLD')
        second = self.service.execute(DAY, TRIGGER_MANUAL, 'P-OLD')
        self.store.close()
        reopened = NightshiftStore(self.path)
        try:
            service = NightshiftService(reopened)
            audit = service.rerun_receipt(DAY)
            manual = next(item for item in audit['triggers']
                          if item['trigger'] == TRIGGER_MANUAL)
            self.assertEqual(
                {sub['area'] for sub in manual['subjobs']},
                {'east', 'west'})
            self.assertTrue(all(sub['reused'] for sub in manual['subjobs']))
            self.assertTrue(all(sub['sha256'] for sub in manual['subjobs']))
        finally:
            reopened.close()

    def test_blocked_run_does_not_change_audit_of_previous_publication(self):
        self.define_day()
        first = self.service.execute(DAY, TRIGGER_SCHEDULED, 'P-OLD')
        self.store.define_edition(
            'E-BROKEN', DAY, 'east', 'east-broken-in', None, complete=False)
        self.service.define_parent(
            'P-BROKEN', DAY, 'P-BROKEN',
            [EditionSlot('east', 'E-BROKEN', 'east-broken-in'),
             EditionSlot('west', 'W-1', 'west-in')])
        self.service.execute(DAY, TRIGGER_MANUAL, 'P-BROKEN')

        audit = self.service.rerun_receipt(DAY)
        self.assertEqual(audit['publication']['publication_id'],
                         first.publication.publication_id)
        self.assertEqual(audit['published_by_trigger'], TRIGGER_SCHEDULED)

    def test_old_reports_readable_independently(self):
        self.define_day()
        first = self.service.execute(DAY, TRIGGER_SCHEDULED, 'P-OLD')
        self.service.register_edition('E-NEW', DAY, 'east', 'east-new-in',
                                      east_records())
        self.service.define_parent(
            'P-NEW', DAY, 'P-NEW',
            [EditionSlot('east', 'E-NEW', 'east-new-in'),
             EditionSlot('west', 'W-1', 'west-in')])
        second = self.service.execute(DAY, TRIGGER_MANUAL, 'P-NEW')
        self.assertTrue(second.published)
        # Both parent tables remain readable, oldest first; the older one is
        # not rewritten when the newer one is published.
        reports = self.service.old_reports(DAY)
        self.assertEqual([r['publication_id'] for r in reports],
                         [first.publication.publication_id,
                          second.publication.publication_id])
        self.assertEqual(reports[0]['slots']['east']['edition_id'], 'E-OLD')
        self.assertEqual(reports[1]['slots']['east']['edition_id'], 'E-NEW')


class TestReaderControl(NightshiftTestCase):
    def test_reader_is_called_only_for_missing_verified_result(self):
        self.define_day()
        calls = []

        def reader(edition):
            calls.append(edition.edition_id)
            return east_records()

        first = self.service.execute(DAY, TRIGGER_SCHEDULED, 'P-OLD',
                                     readers={'east': reader})
        self.assertEqual(calls, ['E-OLD'])
        second = self.service.execute(DAY, TRIGGER_MANUAL, 'P-OLD',
                                      readers={'east': reader})
        self.assertEqual(calls, ['E-OLD'])  # Not called again.
        self.assertTrue(second.areas['east'].reused)

    def test_reader_raising_marks_area_unreadable(self):
        self.define_day()

        def reader(edition):
            raise EditionUnreadable('file chunk missing')

        result = self.service.execute(DAY, TRIGGER_MANUAL, 'P-OLD',
                                      readers={'east': reader})
        self.assertTrue(result.blocked)
        self.assertEqual(result.areas['east'].reason, 'unreadable')
        self.assertTrue(result.areas['west'].ok)

    def test_partial_edition_is_not_reused(self):
        self.define_day(complete_east=False)
        first = self.service.execute(DAY, TRIGGER_MANUAL, 'P-OLD')
        self.assertTrue(first.blocked)
        self.assertEqual(first.areas['east'].reason, 'incomplete')
        # A subsequent complete attempt must fetch anew, not adopt partial.
        self.service.register_edition('E-OLD', DAY, 'east', 'east-old-in',
                                      east_records(), complete=True)
        second = self.service.execute(DAY, TRIGGER_MANUAL, 'P-OLD')
        self.assertTrue(second.published)


if __name__ == '__main__':
    unittest.main()
