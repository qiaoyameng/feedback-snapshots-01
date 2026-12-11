"""Huey task wrappers for the night-shift workflow.

The scheduler and the supervisor's manual re-run each enqueue these tasks.
The tasks are ordinary ``def`` functions; all durability lives in the store,
so a re-enqueue after a crash is safe.

Create the tasks with :func:`register_tasks`; the returned object exposes
``scheduled_night_table`` and ``manual_night_table`` tasks bound to the given
Huey instance and service.
"""

from __future__ import annotations

from typing import Dict
from typing import Optional

from huey import crontab

from nightshift.model import TRIGGER_MANUAL
from nightshift.model import TRIGGER_SCHEDULED
from nightshift.service import NightshiftService
from nightshift.service import Reader


class NightshiftTasks(object):
    def __init__(self, huey, service: NightshiftService):
        self.huey = huey
        self.service = service

        @huey.task()
        def scheduled_night_table(day: str, parent_edition_id: str,
                                  run_id: Optional[str] = None):
            return self._run(TRIGGER_SCHEDULED, day, parent_edition_id,
                             run_id)

        @huey.task()
        def manual_night_table(day: str, parent_edition_id: str,
                               run_id: Optional[str] = None):
            return self._run(TRIGGER_MANUAL, day, parent_edition_id, run_id)

        @huey.periodic_task(crontab(minute='0', hour='23'))
        def scheduled_night_table_tick(day: Optional[str] = None,
                                       parent_edition_id: Optional[str] = None):
            # Periodic tasks are enqueued with no arguments.  With no day or
            # edition the tick resolves today and the newest parent edition
            # defined for it, so a scheduler can run unattended.
            return self._tick(day, parent_edition_id)

        self.scheduled_night_table = scheduled_night_table
        self.manual_night_table = manual_night_table
        self.scheduled_night_table_tick = scheduled_night_table_tick

    def _current_day(self) -> str:
        return self.service.store.conn.execute(
            "select date('now') as d").fetchone()['d']

    def _tick(self, day: Optional[str], parent_edition_id: Optional[str]
              ) -> Dict:
        day = day or self._current_day()
        if parent_edition_id is None:
            row = self.service.store.conn.execute(
                'select parent_edition_id from parent_editions '
                'where day = ? order by created_at desc, '
                'parent_edition_id desc limit 1', (day,)).fetchone()
            if row is None:
                return {
                    'day': day,
                    'published': False,
                    'reused': False,
                    'blocked': False,
                    'missing_areas': [],
                    'publish_receipt': None,
                    'run': None,
                    'areas': {},
                    'detail': {'reason': 'no parent edition defined'},
                }
            parent_edition_id = row['parent_edition_id']
        return self._run(TRIGGER_SCHEDULED, day, parent_edition_id, None)

    def _run(self, trigger: str, day: str, parent_edition_id: str,
             run_id: Optional[str]) -> Dict:
        result = self.service.execute(
            day, trigger, parent_edition_id=parent_edition_id, run_id=run_id)
        return result.to_dict()


def register_tasks(huey, service: NightshiftService,
                   readers: Optional[Dict[str, Reader]] = None
                   ) -> NightshiftTasks:
    if readers:
        for area, reader in readers.items():
            service.set_reader(area, reader)
    return NightshiftTasks(huey, service)
