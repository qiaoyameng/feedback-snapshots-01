"""GSB-62827: three-feed duty-report dispatch scenario.

A deterministic, locally-runnable reconstruction of the incident described in
the GSB1109-PERSONAL-62827 task:

* a confirmed-empty legal feed (must not be retried / over-dispatched);
* a feed interrupted after response headers (quota spent, incomplete
  representation, retry after per-site cooldown and later success);
* a subscription that never acquired a tick seat (no request, no quota, and
  receives its first seat after session restart).

The scheduler uses a controlled clock, per-site budget ledger and cooldowns,
tick dispatch seats, and JSON state persistence. All parsing runs through the
real :func:`feedparser.parse` call path against local ``responses`` feeds.
"""

from .clock import T0, FakeClock, format_hm, format_ts
from .model import CONFIRMED_EMPTY, FEED_OK, INTERRUPTED, SKIP_NO_SEAT
from .scheduler import Scheduler

__all__ = [
    "FakeClock",
    "T0",
    "format_hm",
    "format_ts",
    "Scheduler",
    "CONFIRMED_EMPTY",
    "FEED_OK",
    "INTERRUPTED",
    "SKIP_NO_SEAT",
]
