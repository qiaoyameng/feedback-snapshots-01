"""
Night-shift table publication on top of Huey.

The package models one business fact: a night-shift table for a given day and
work area may be produced by the scheduler, re-run by a supervisor, or both at
almost the same time.  Exactly one *parent* table may be published for the
day; every trigger observes a receipt, and a trigger that arrives after an
accurate result already exists reuses that result instead of running it again.

Public entry points live in :mod:`nightshift.service` (the durable workflow)
and :mod:`nightshift.tasks` (the Huey task wrappers).
"""

from nightshift.model import (
    Edition,
    EditionSlot,
    EditionUnreadable,
    ParentEdition,
    Publication,
    Subjob,
    TriggerRun,
)
from nightshift.store import NightshiftStore
from nightshift.service import NightshiftService

__all__ = (
    'Edition',
    'EditionSlot',
    'EditionUnreadable',
    'NightshiftService',
    'NightshiftStore',
    'ParentEdition',
    'Publication',
    'Subjob',
    'TriggerRun',
)
