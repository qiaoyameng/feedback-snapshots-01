import os
import tempfile
import unittest

from huey import SqliteHuey

from nightshift.model import EditionSlot
from nightshift.service import NightshiftService
from nightshift.store import NightshiftStore
from nightshift.tasks import register_tasks


DAY = '2026-12-12'


class TestEndToEnd(unittest.TestCase):
    """Run the tasks through a real Huey consumer against shared storage."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.huey = SqliteHuey(
            'nightshift-e2e',
            filename=os.path.join(self.tmp.name, 'huey.db'))
        self.store = NightshiftStore(
            os.path.join(self.tmp.name, 'nightshift.sqlite'))
        self.service = NightshiftService(self.store)
        self.service.register_edition(
            'E-1', DAY, 'east', 'east-in',
            [{'line': 1, 'quantity': 3, 'code': 'E-1'}])
        self.service.register_edition(
            'W-1', DAY, 'west', 'west-in',
            [{'line': 1, 'quantity': 5, 'code': 'W-1'}])
        self.service.define_parent(
            'P-1', DAY, 'P-1',
            [EditionSlot('east', 'E-1', 'east-in'),
             EditionSlot('west', 'W-1', 'west-in')])
        self.tasks = register_tasks(self.huey, self.service)

    def tearDown(self):
        self.store.close()
        self.huey.storage.close()
        self.tmp.cleanup()

    def test_scheduled_and_manual_through_consumer(self):
        consumer = self.huey.create_consumer(
            workers=2, check_worker_health=False)
        consumer.start()
        try:
            scheduled = self.tasks.scheduled_night_table(DAY, 'P-1')
            manual = self.tasks.manual_night_table(DAY, 'P-1')
            first = scheduled.get(blocking=True, timeout=10)
            second = manual.get(blocking=True, timeout=10)
        finally:
            consumer.stop(graceful=True)

        self.assertEqual(sorted([first['published'], second['published']]),
                         [False, True])
        self.assertEqual(
            first['publish_receipt']['publication']['publication_id'],
            second['publish_receipt']['publication']['publication_id'])

        # Re-open from disk to prove the audit survives the consumer.
        self.store.close()
        reopened = NightshiftStore(os.path.join(self.tmp.name,
                                                'nightshift.sqlite'))
        try:
            service = NightshiftService(reopened)
            audit = service.rerun_receipt(DAY)
            publishers = [item for item in audit['triggers']
                          if item['published_by_this_run']]
            reusers = [item for item in audit['triggers']
                       if item['reused_same_publication']]
            self.assertEqual(len(publishers), 1)
            self.assertEqual(len(reusers), 1)
            self.assertEqual(audit['published_by_trigger'],
                             publishers[0]['trigger'])
            self.assertEqual(
                audit['published_by_run'], publishers[0]['run_id'])
        finally:
            reopened.close()


if __name__ == '__main__':
    unittest.main()
