"""Huey task definitions and scheduling helpers for booking intake.

The queue is the repository's own :mod:`huey` package.  During an upgrade two
task shapes coexist in the schedule:

``collect_legacy``
    The pre-upgrade collection task.  Its single positional argument is the
    inbox directory that was used as the booking parameter.

``collect_source``
    The upgraded collection task.  Its single positional argument is the
    stable data source identifier.

Both shapes are scheduled at the booking's *agreed* due time.  The intake
records the mapping from a scheduled task's id to its booking, so the agreed
due order is available from the schedule itself and never has to be re-derived
from the order in which requests were inserted or upgraded.
"""

from huey import MemoryHuey


FORMAT_BY_TASK = {
    'collect_legacy': 'legacy',
    'collect_source': 'source',
}


class CollectionTasks(object):
    """The two collection task shapes registered on one Huey instance."""

    def __init__(self, huey):
        self.huey = huey

        @huey.task()
        def collect_legacy(directory):
            """Old-format collection task -- argument is an inbox directory."""
            return {'format': 'legacy', 'argument': directory}

        @huey.task()
        def collect_source(source_id):
            """New-format collection task -- argument is a stable source id."""
            return {'format': 'source', 'argument': source_id}

        self.handlers = {'legacy': collect_legacy,
                         'source': collect_source}

    def schedule(self, kind, argument, eta, request_id=None):
        return self.handlers[kind].schedule(args=(argument,), eta=eta,
                                            id=request_id)


def create_huey(name='booking-intake'):
    """Create an isolated queue with both collection task shapes."""
    huey = MemoryHuey(name, utc=False)
    return huey, CollectionTasks(huey)


def format_of(task):
    """Return the request format implied by a scheduled Huey task."""
    return FORMAT_BY_TASK.get(task.name)
