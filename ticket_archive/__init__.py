"""Ticket import and occurrence-based archive reads.

The archive deliberately separates three ideas that look alike in raw ticket
forms:

* an *occurrence* - one physical measurement run, identified by the original
  return-ticket number (``origin_no``), not by an activity name plus a run
  number;
* a *form* - one piece of paper pointing at an occurrence, either a source
  ticket, a correction, or a supplement;
* a *release* - a published, immutable read of the archive.

Corrections and supplements cite an occurrence directly.  They are never
matched by activity name and run number, because a run number is only unique
inside one device generation (or one start batch).
"""

from .archive import Archive, Release, TicketError
from .model import FormKind, FormStatus, Occurrence, TicketForm
from .render import columns, render_rows

__all__ = [
    "Archive",
    "FormKind",
    "FormStatus",
    "Occurrence",
    "Release",
    "TicketError",
    "TicketForm",
    "columns",
    "render_rows",
]
