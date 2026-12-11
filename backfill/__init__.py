"""Counter-scoped backfill settlement.

The backfill stream carries two kinds of documents:

* a **main document** (``主件``) that states a value for a batch number,
* a **correction** (``更正``) that amends a batch number already known or
  still to arrive.

Batch numbers are only unique per counter (``柜台``): counter ``甲`` and
counter ``乙`` may both use batch number ``M1`` and mean different things.
Every lookup in this package is therefore keyed by ``(counter, batch_no)``
and never by ``batch_no`` alone.

Transport acknowledgement and business posting are separate states.  A
broker ACK only proves that a message reached the consumer; it does not
prove that its value was recorded.  :class:`Ledger` records both, plus the
``awaiting_pair`` state of a correction whose main document has not arrived
yet, so every message can be audited afterwards.
"""

from __future__ import annotations

from .ledger import (
    Document,
    Envelope,
    EnvelopeError,
    Event,
    IngestResult,
    Ledger,
    MessageKind,
    MessageRecord,
    MessageStatus,
    Receipt,
    ReportRow,
)

__all__ = (
    'Document', 'Envelope', 'EnvelopeError', 'Event', 'IngestResult',
    'Ledger', 'MessageKind', 'MessageRecord', 'MessageStatus', 'Receipt',
    'ReportRow',
)
