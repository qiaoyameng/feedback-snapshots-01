import unittest

from huey import MemoryHuey

from nightshift.model import EditionSlot
from nightshift.service import NightshiftService
from nightshift.store import NightshiftStore
from nightshift.tasks import register_tasks


DAY = '2026-12-12'


class TestHueyTasks(unittest.TestCase):
    def setUp(self):
        self.store = NightshiftStore(':memory:')
        self.service = NightshiftService(self.store)
        self.service.register_edition(
            'E-1', DAY, 'east', 'east-in',
            [{'line': 1, 'quantity': 2, 'code': 'E-1'}])
        self.service.register_edition(
            'W-1', DAY, 'west', 'west-in',
            [{'line': 1, 'quantity': 5, 'code': 'W-1'}])
        self.service.define_parent(
            'P-1', DAY, 'P-1',
            [EditionSlot('east', 'E-1', 'east-in'),
             EditionSlot('west', 'W-1', 'west-in')])
        self.huey = MemoryHuey(immediate=True)

    def tearDown(self):
        self.store.close()

    def test_tasks_publish_once_in_immediate_mode(self):
        tasks = register_tasks(self.huey, self.service)
        first = tasks.scheduled_night_table(DAY, 'P-1')
        second = tasks.manual_night_table(DAY, 'P-1')

        self.assertTrue(first()['published'])
        second_payload = second()
        self.assertTrue(second_payload['reused'])
        self.assertEqual(first()['publish_receipt']['publication']
                         ['publication_id'],
                         second_payload['publish_receipt']['publication']
                         ['publication_id'])

    def test_manual_night_table_reuses_scheduled_result(self):
        tasks = register_tasks(self.huey, self.service)
        tasks.scheduled_night_table(DAY, 'P-1')
        result = tasks.manual_night_table(DAY, 'P-1')
        payload = result()
        self.assertTrue(payload['reused'])
        self.assertEqual(set(payload['areas']), {'east', 'west'})
        self.assertTrue(all(area['reused']
                            for area in payload['areas'].values()))

    def test_periodic_tick_uses_newest_parent_edition(self):
        self.huey.immediate = False
        self.huey.storage = self.huey.get_immediate_storage()
        tasks = register_tasks(self.huey, self.service)
        # Periodic tasks are enqueued with no arguments; the tick must resolve
        # today's newest parent edition on its own.
        today = self.store.conn.execute(
            "select date('now') as d").fetchone()['d']
        self.service.register_edition(
            'E-T', today, 'east', 'east-t',
            [{'line': 1, 'quantity': 2, 'code': 'E-T'}])
        self.service.register_edition(
            'W-T', today, 'west', 'west-t',
            [{'line': 1, 'quantity': 5, 'code': 'W-T'}])
        self.service.define_parent(
            'P-T', today, 'P-T',
            [EditionSlot('east', 'E-T', 'east-t'),
             EditionSlot('west', 'W-T', 'west-t')])

        self.huey.enqueue(tasks.scheduled_night_table_tick.s())
        self.assertEqual(len(self.huey), 1)
        task = self.huey.dequeue()
        payload = self.huey.execute(task)
        self.assertTrue(payload['published'])
        self.assertEqual(payload['run']['trigger'], 'scheduled')

    def test_periodic_tick_without_parent_edition_is_a_noop(self):
        tasks = register_tasks(self.huey, self.service)
        payload = tasks.scheduled_night_table_tick.call_local(
            day='1999-01-01')
        self.assertFalse(payload['published'])
        self.assertEqual(payload['detail']['reason'],
                         'no parent edition defined')


if __name__ == '__main__':
    unittest.main()
