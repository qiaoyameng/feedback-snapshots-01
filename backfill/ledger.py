"""Persistent, counter-scoped backfill settlement ledger.

The ledger keeps four things apart that a broker does not:

* whether a message was acknowledged by the transport,
* whether its document was posted into the business record,
* whether a correction is still waiting for the main document it amends,
* what a daily report contained when it was issued.

Only ``(counter, batch_no)`` identifies a business batch.  ``batch_no`` on
its own is reused by every counter, so no lookup in this module ever keys on
it alone.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from threading import RLock

__all__ = (
    'Document', 'Envelope', 'Event', 'IngestResult', 'Ledger', 'MessageKind',
    'MessageRecord', 'MessageStatus', 'ReportRow', 'Receipt',
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    message_id TEXT PRIMARY KEY,
    counter TEXT NOT NULL,
    batch_no TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('main', 'correction')),
    value INTEGER,
    delta INTEGER,
    status TEXT NOT NULL,
    acknowledged INTEGER NOT NULL DEFAULT 0,
    deliveries INTEGER NOT NULL DEFAULT 1,
    duplicate_of TEXT,
    detail TEXT NOT NULL DEFAULT '',
    received_at TEXT NOT NULL,
    posted_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_messages_batch
    ON messages (counter, batch_no);

CREATE TABLE IF NOT EXISTS receipts (
    counter TEXT NOT NULL,
    batch_no TEXT NOT NULL,
    receipt_id TEXT NOT NULL UNIQUE,
    value INTEGER NOT NULL,
    version INTEGER NOT NULL,
    posted_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (counter, batch_no)
);

CREATE TABLE IF NOT EXISTS pending_corrections (
    pending_id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL UNIQUE REFERENCES messages (message_id),
    counter TEXT NOT NULL,
    batch_no TEXT NOT NULL,
    value INTEGER,
    delta INTEGER,
    received_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pending_batch
    ON pending_corrections (counter, batch_no, pending_id);

CREATE TABLE IF NOT EXISTS daily_reports (
    report_date TEXT PRIMARY KEY,
    issued_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_report_rows (
    report_date TEXT NOT NULL REFERENCES daily_reports (report_date),
    counter TEXT NOT NULL,
    batch_no TEXT NOT NULL,
    value INTEGER NOT NULL,
    receipt_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    generated_at TEXT NOT NULL,
    PRIMARY KEY (report_date, counter, batch_no)
);

CREATE TABLE IF NOT EXISTS events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT,
    counter TEXT,
    batch_no TEXT,
    event_type TEXT NOT NULL,
    at TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_events_message ON events (message_id);
"""


class MessageKind(str, Enum):
    """The two documents carried by the backfill stream."""

    MAIN = 'main'
    CORRECTION = 'correction'


class MessageStatus(str, Enum):
    """How far one message got through the ledger."""

    #: The transport acknowledged it, but it has not been posted.
    ACK_ONLY = 'ack_only'
    #: A correction whose main document has not arrived yet.
    AWAITING_PAIR = 'awaiting_pair'
    #: Its document is part of the counter's posted business record.
    POSTED = 'posted'


class EnvelopeError(ValueError):
    """A received envelope is not usable as a backfill document."""


def _now():
    return datetime.now(timezone.utc).isoformat()


def _require_text(name, value):
    if not isinstance(value, str) or not value:
        raise EnvelopeError(f'{name} must be a non-empty string')
    return value


def _require_int(name, value):
    if isinstance(value, bool) or not isinstance(value, int):
        raise EnvelopeError(f'{name} must be an integer')
    return value


@dataclass(frozen=True)
class Envelope:
    """One received backfill message.

    ``message_id`` identifies the transmission and is what redelivery
    repeats.  ``counter`` and ``batch_no`` identify the business batch.
    A main document carries ``value``; a correction carries either the new
    absolute ``value`` or a ``delta`` to add to the posted value.
    """

    message_id: str
    counter: str
    batch_no: str
    kind: MessageKind
    value: int | None = None
    delta: int | None = None

    def __post_init__(self):
        _require_text('message_id', self.message_id)
        _require_text('counter', self.counter)
        _require_text('batch_no', self.batch_no)
        try:
            kind = MessageKind(self.kind)
        except ValueError:
            raise EnvelopeError(
                f'unknown message kind: {self.kind!r}') from None
        object.__setattr__(self, 'kind', kind)

        if kind is MessageKind.MAIN:
            if self.value is None:
                raise EnvelopeError('a main document requires a value')
            if self.delta is not None:
                raise EnvelopeError('a main document cannot carry a delta')
            _require_int('value', self.value)
        else:
            if self.value is None and self.delta is None:
                raise EnvelopeError(
                    'a correction requires a value or a delta')
            if self.value is not None and self.delta is not None:
                raise EnvelopeError(
                    'a correction carries a value or a delta, not both')
            if self.value is not None:
                _require_int('value', self.value)
            else:
                _require_int('delta', self.delta)

    @property
    def corrects(self):
        """The main document this correction amends."""
        return (self.counter, self.batch_no)


@dataclass(frozen=True)
class Receipt:
    """The single receipt a counter has for one of its batch numbers."""

    counter: str
    batch_no: str
    receipt_id: str
    value: int
    version: int
    posted_at: str
    updated_at: str


@dataclass(frozen=True)
class Document:
    """The posted business fact, as read back by counter and batch number."""

    counter: str
    batch_no: str
    value: int
    receipt_id: str
    version: int
    updated_at: str


@dataclass(frozen=True)
class MessageRecord:
    """The audit record for one message id."""

    message_id: str
    counter: str
    batch_no: str
    kind: MessageKind
    status: MessageStatus
    acknowledged: bool
    deliveries: int
    duplicate_of: str | None
    detail: str
    received_at: str
    posted_at: str | None


@dataclass(frozen=True)
class Event:
    """One entry of the append-only audit trail."""

    event_id: int
    message_id: str | None
    counter: str | None
    batch_no: str | None
    event_type: str
    at: str
    detail: str


@dataclass(frozen=True)
class ReportRow:
    """One snapshot line of an issued daily report."""

    report_date: str
    counter: str
    batch_no: str
    value: int
    receipt_id: str
    version: int
    generated_at: str


@dataclass(frozen=True)
class IngestResult:
    """Outcome of receiving one envelope.

    ``applied`` is true only when this call changed the posted record.
    ``duplicate`` is true when the same business document was already on
    file and nothing was re-applied.  ``paired`` counts corrections that
    were waiting and became applicable because this main document arrived.
    """

    message: MessageRecord
    applied: bool
    duplicate: bool
    paired: int = 0
    receipt: Receipt | None = None


class Ledger:
    """SQLite-backed settlement ledger.

    Pass ``':memory:'`` for a throwaway ledger, or a path for one that
    survives a restart.  All operations are serialised with a lock, and
    every write runs in an ``IMMEDIATE`` transaction so a crash leaves
    either the receipt change or nothing at all.
    """

    def __init__(self, path=':memory:'):
        self.path = path
        self._lock = RLock()
        self._db = sqlite3.connect(
            path, check_same_thread=False, isolation_level=None,
        )
        self._db.row_factory = sqlite3.Row
        self._db.execute('PRAGMA foreign_keys = ON')
        self._db.executescript(SCHEMA)

    # -- lifecycle -----------------------------------------------------

    def close(self):
        with self._lock:
            self._db.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()

    @contextmanager
    def _write(self):
        with self._lock:
            self._db.execute('BEGIN IMMEDIATE')
            try:
                yield self._db
            except BaseException:
                self._db.execute('ROLLBACK')
                raise
            else:
                self._db.execute('COMMIT')

    @staticmethod
    def _event(conn, event_type, *, message=None, counter=None, batch_no=None,
               detail=''):
        conn.execute(
            'INSERT INTO events '
            '(message_id, counter, batch_no, event_type, at, detail) '
            'VALUES (?, ?, ?, ?, ?, ?)',
            (
                message.message_id if message is not None else None,
                counter if counter is not None else (
                    message.counter if message is not None else None),
                batch_no if batch_no is not None else (
                    message.batch_no if message is not None else None),
                event_type,
                _now(),
                detail,
            ),
        )

    # -- receiving -----------------------------------------------------

    def record_transport_ack(self, envelope):
        """Record only the transport acknowledgement for *envelope*.

        This is the first state of the audit trail and is not business
        posting.  Calling it again for the same message id is harmless.
        """
        with self._write() as conn:
            row = conn.execute(
                'SELECT * FROM messages WHERE message_id = ?',
                (envelope.message_id,),
            ).fetchone()
            if row is None:
                conn.execute(
                    'INSERT INTO messages '
                    '(message_id, counter, batch_no, kind, value, delta, '
                    ' status, acknowledged, deliveries, received_at) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, 1, 1, ?)',
                    (
                        envelope.message_id, envelope.counter,
                        envelope.batch_no, envelope.kind.value,
                        envelope.value, envelope.delta,
                        MessageStatus.ACK_ONLY.value, _now(),
                    ),
                )
                self._event(conn, 'transport_ack', message=envelope)
            else:
                self._same_identity(self._message_row_from(row), envelope)
                conn.execute(
                    'UPDATE messages SET deliveries = deliveries + 1 '
                    'WHERE message_id = ?',
                    (envelope.message_id,),
                )
                if not row['acknowledged']:
                    conn.execute(
                        'UPDATE messages SET acknowledged = 1 '
                        'WHERE message_id = ?',
                        (envelope.message_id,),
                    )
                    self._event(conn, 'transport_ack', message=envelope)
        return self.message(envelope.message_id)

    def receive(self, envelope, acknowledge=True):
        """Receive one envelope and settle it where possible.

        ``acknowledge=False`` models a crash between posting and the
        transport confirmation: the document is posted, but the transport
        ack is not recorded.  Redelivering the same ``message_id`` later
        completes the ack without re-applying the document.
        """
        with self._write() as conn:
            row = conn.execute(
                'SELECT * FROM messages WHERE message_id = ?',
                (envelope.message_id,),
            ).fetchone()

            if row is None:
                conn.execute(
                    'INSERT INTO messages '
                    '(message_id, counter, batch_no, kind, value, delta, '
                    ' status, acknowledged, deliveries, received_at) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)',
                    (
                        envelope.message_id, envelope.counter,
                        envelope.batch_no, envelope.kind.value,
                        envelope.value, envelope.delta,
                        MessageStatus.ACK_ONLY.value,
                        int(acknowledge), _now(),
                    ),
                )
                return self._settle_new(conn, envelope, acknowledge)
            return self._settle_existing(conn, envelope, acknowledge)

    def receive_many(self, envelopes, acknowledge=True):
        """Receive envelopes in order, returning one result per envelope."""
        return [self.receive(envelope, acknowledge=acknowledge)
                for envelope in envelopes]

    def _settle_new(self, conn, envelope, acknowledge):
        if acknowledge:
            self._event(conn, 'transport_ack', message=envelope)
        if envelope.kind is MessageKind.MAIN:
            return self._post_main(conn, envelope)
        receipt = self._receipt_row(conn, envelope.counter, envelope.batch_no)
        if receipt is None:
            return self._await_pair(conn, envelope)

        self._apply_correction(conn, receipt, envelope)
        conn.execute(
            'UPDATE messages SET status = ?, posted_at = ? '
            'WHERE message_id = ?',
            (MessageStatus.POSTED.value, _now(), envelope.message_id),
        )
        self._event(conn, 'correction_posted', message=envelope)
        return IngestResult(
            message=self._message_row(conn, envelope.message_id),
            applied=True,
            duplicate=False,
            receipt=self._receipt_result(
                conn, envelope.counter, envelope.batch_no),
        )

    def _settle_existing(self, conn, envelope, acknowledge):
        row = self._message_row(conn, envelope.message_id)
        self._same_identity(row, envelope)
        if acknowledge and not row.acknowledged:
            conn.execute(
                'UPDATE messages SET acknowledged = 1 WHERE message_id = ?',
                (envelope.message_id,),
            )
            self._event(conn, 'transport_ack', message=envelope)
            row = self._message_row(conn, envelope.message_id)

        if row.status is not MessageStatus.ACK_ONLY:
            conn.execute(
                'UPDATE messages SET deliveries = deliveries + 1 '
                'WHERE message_id = ?',
                (envelope.message_id,),
            )
            self._event(
                conn, 'duplicate',
                message=envelope,
                detail=f'already {row.status.value}',
            )
            return IngestResult(
                message=self._message_row(conn, envelope.message_id),
                applied=False,
                duplicate=True,
                receipt=self._receipt_result(
                    conn, envelope.counter, envelope.batch_no),
            )

        # The first delivery recorded only the transport ack; settle it now.
        # This is still the same delivery, so its count does not grow.
        if envelope.kind is MessageKind.MAIN:
            result = self._post_main(conn, envelope)
        else:
            receipt = self._receipt_row(
                conn, envelope.counter, envelope.batch_no)
            if receipt is None:
                result = self._await_pair(conn, envelope)
            else:
                self._apply_correction(conn, receipt, envelope)
                conn.execute(
                    'UPDATE messages SET status = ?, posted_at = ? '
                    'WHERE message_id = ?',
                    (MessageStatus.POSTED.value, _now(),
                     envelope.message_id),
                )
                self._event(conn, 'correction_posted', message=envelope)
                result = IngestResult(
                    message=self._message_row(conn, envelope.message_id),
                    applied=True,
                    duplicate=False,
                    receipt=self._receipt_result(
                        conn, envelope.counter, envelope.batch_no),
                )
        return result

    def _post_main(self, conn, envelope):
        receipt = self._receipt_row(conn, envelope.counter, envelope.batch_no)
        if receipt is not None:
            # Another main document already settled this counter's batch.
            # Never let it overwrite the existing receipt, and never let a
            # receipt from a different counter stand in for this one.
            conn.execute(
                'UPDATE messages '
                'SET status = ?, duplicate_of = ?, detail = ?, posted_at = ? '
                'WHERE message_id = ?',
                (
                    MessageStatus.ACK_ONLY.value, receipt['receipt_id'],
                    'main already posted', _now(), envelope.message_id,
                ),
            )
            self._event(
                conn, 'main_already_posted', message=envelope,
                detail=receipt['receipt_id'],
            )
            return IngestResult(
                message=self._message_row(conn, envelope.message_id),
                applied=False,
                duplicate=True,
                receipt=self._receipt_result(
                    conn, envelope.counter, envelope.batch_no),
            )

        now = _now()
        receipt_id = f'RCPT:{envelope.counter}:{envelope.batch_no}'
        conn.execute(
            'INSERT INTO receipts '
            '(counter, batch_no, receipt_id, value, version, posted_at, '
            ' updated_at) VALUES (?, ?, ?, ?, 1, ?, ?)',
            (
                envelope.counter, envelope.batch_no, receipt_id,
                envelope.value, now, now,
            ),
        )
        conn.execute(
            'UPDATE messages SET status = ?, posted_at = ? '
            'WHERE message_id = ?',
            (MessageStatus.POSTED.value, now, envelope.message_id),
        )
        self._event(conn, 'main_posted', message=envelope, detail=receipt_id)

        paired = self._apply_pending(conn, receipt_id)
        return IngestResult(
            message=self._message_row(conn, envelope.message_id),
            applied=True,
            duplicate=False,
            paired=paired,
            receipt=self._receipt_result(
                conn, envelope.counter, envelope.batch_no),
        )

    def _await_pair(self, conn, envelope):
        conn.execute(
            'UPDATE messages SET status = ?, detail = ? WHERE message_id = ?',
            (
                MessageStatus.AWAITING_PAIR.value,
                'main document not received', envelope.message_id,
            ),
        )
        conn.execute(
            'INSERT INTO pending_corrections '
            '(message_id, counter, batch_no, value, delta, received_at) '
            'VALUES (?, ?, ?, ?, ?, ?)',
            (
                envelope.message_id, envelope.counter, envelope.batch_no,
                envelope.value, envelope.delta, _now(),
            ),
        )
        self._event(conn, 'awaiting_pair', message=envelope)
        return IngestResult(
            message=self._message_row(conn, envelope.message_id),
            applied=False,
            duplicate=False,
        )

    def _apply_pending(self, conn, receipt_id):
        receipt = conn.execute(
            'SELECT * FROM receipts WHERE receipt_id = ?', (receipt_id,),
        ).fetchone()
        pending = conn.execute(
            'SELECT * FROM pending_corrections '
            'WHERE counter = ? AND batch_no = ? ORDER BY pending_id',
            (receipt['counter'], receipt['batch_no']),
        ).fetchall()
        for correction in pending:
            self._apply_values(
                conn, receipt_id, receipt,
                correction['value'], correction['delta'],
            )
            conn.execute(
                'UPDATE messages SET status = ?, posted_at = ?, detail = ? '
                'WHERE message_id = ?',
                (
                    MessageStatus.POSTED.value, _now(), 'paired with main',
                    correction['message_id'],
                ),
            )
            conn.execute(
                'DELETE FROM pending_corrections WHERE pending_id = ?',
                (correction['pending_id'],),
            )
            self._event(
                conn, 'paired', counter=receipt['counter'],
                batch_no=receipt['batch_no'],
                detail=correction['message_id'],
            )
            receipt = conn.execute(
                'SELECT * FROM receipts WHERE receipt_id = ?', (receipt_id,),
            ).fetchone()
        return len(pending)

    def _apply_correction(self, conn, receipt, envelope):
        self._apply_values(
            conn, receipt['receipt_id'], receipt,
            envelope.value, envelope.delta,
        )

    @staticmethod
    def _apply_values(conn, receipt_id, receipt, value, delta):
        current = receipt['value']
        new_value = value if value is not None else current + delta
        conn.execute(
            'UPDATE receipts SET value = ?, version = version + 1, '
            'updated_at = ? WHERE receipt_id = ?',
            (new_value, _now(), receipt_id),
        )

    # -- reading -------------------------------------------------------

    def fact(self, counter, batch_no):
        """Return the posted fact for this counter's batch, or ``None``."""
        with self._lock:
            row = self._db.execute(
                'SELECT * FROM receipts WHERE counter = ? AND batch_no = ?',
                (counter, batch_no),
            ).fetchone()
        return self._document_row(row)

    def receipt(self, counter, batch_no):
        with self._lock:
            row = self._db.execute(
                'SELECT * FROM receipts WHERE counter = ? AND batch_no = ?',
                (counter, batch_no),
            ).fetchone()
        return self._receipt_row_from(row)

    def receipts(self, counter=None):
        with self._lock:
            if counter is None:
                rows = self._db.execute(
                    'SELECT * FROM receipts ORDER BY counter, batch_no',
                ).fetchall()
            else:
                rows = self._db.execute(
                    'SELECT * FROM receipts WHERE counter = ? '
                    'ORDER BY batch_no', (counter,),
                ).fetchall()
        return [self._receipt_row_from(row) for row in rows]

    def message(self, message_id):
        with self._lock:
            row = self._db.execute(
                'SELECT * FROM messages WHERE message_id = ?', (message_id,),
            ).fetchone()
        if row is None:
            raise KeyError(message_id)
        return self._message_row_from(row)

    def messages(self, counter=None, batch_no=None):
        query = 'SELECT * FROM messages'
        clauses, args = [], []
        if counter is not None:
            clauses.append('counter = ?')
            args.append(counter)
        if batch_no is not None:
            clauses.append('batch_no = ?')
            args.append(batch_no)
        if clauses:
            query += ' WHERE ' + ' AND '.join(clauses)
        query += ' ORDER BY received_at, message_id'
        with self._lock:
            rows = self._db.execute(query, args).fetchall()
        return [self._message_row_from(row) for row in rows]

    def awaiting_pair(self, counter=None, batch_no=None):
        query = (
            "SELECT * FROM messages WHERE status = 'awaiting_pair'"
        )
        args = []
        if counter is not None:
            query += ' AND counter = ?'
            args.append(counter)
        if batch_no is not None:
            query += ' AND batch_no = ?'
            args.append(batch_no)
        query += ' ORDER BY received_at, message_id'
        with self._lock:
            rows = self._db.execute(query, args).fetchall()
        return [self._message_row_from(row) for row in rows]

    def events(self, message_id=None):
        if message_id is None:
            query = 'SELECT * FROM events ORDER BY event_id'
            args = ()
        else:
            query = ('SELECT * FROM events WHERE message_id = ? '
                     'ORDER BY event_id')
            args = (message_id,)
        with self._lock:
            rows = self._db.execute(query, args).fetchall()
        return [
            Event(
                event_id=row['event_id'],
                message_id=row['message_id'],
                counter=row['counter'],
                batch_no=row['batch_no'],
                event_type=row['event_type'],
                at=row['at'],
                detail=row['detail'],
            )
            for row in rows
        ]

    # -- daily reports -------------------------------------------------

    def issue_daily(self, report_date, counters=None):
        """Issue an immutable snapshot for *report_date*.

        Re-issuing an existing date returns its original rows unchanged, so
        reports already published stay readable after later corrections.
        """
        _require_text('report_date', report_date)
        with self._write() as conn:
            issued = conn.execute(
                'SELECT 1 FROM daily_reports WHERE report_date = ?',
                (report_date,),
            ).fetchone()
            if issued is not None:
                return self._report_rows(conn, report_date)

            now = _now()
            conn.execute(
                'INSERT INTO daily_reports (report_date, issued_at) '
                'VALUES (?, ?)', (report_date, now),
            )
            if counters is None:
                receipts = conn.execute(
                    'SELECT * FROM receipts ORDER BY counter, batch_no',
                ).fetchall()
            else:
                wanted = list(counters)
                if not wanted:
                    receipts = []
                else:
                    marks = ','.join('?' * len(wanted))
                    receipts = conn.execute(
                        f'SELECT * FROM receipts WHERE counter IN ({marks}) '
                        'ORDER BY counter, batch_no', wanted,
                    ).fetchall()
            for receipt in receipts:
                conn.execute(
                    'INSERT INTO daily_report_rows '
                    '(report_date, counter, batch_no, value, receipt_id, '
                    ' version, generated_at) VALUES (?, ?, ?, ?, ?, ?, ?)',
                    (
                        report_date, receipt['counter'], receipt['batch_no'],
                        receipt['value'], receipt['receipt_id'],
                        receipt['version'], now,
                    ),
                )
            self._event(conn, 'daily_report_issued', detail=report_date)
            return self._report_rows(conn, report_date)

    def daily_report(self, report_date):
        with self._lock:
            return self._report_rows(self._db, report_date)

    def report_dates(self):
        with self._lock:
            rows = self._db.execute(
                'SELECT report_date FROM daily_reports ORDER BY report_date',
            ).fetchall()
        return [row['report_date'] for row in rows]

    @staticmethod
    def _report_rows(conn, report_date):
        rows = conn.execute(
            'SELECT * FROM daily_report_rows WHERE report_date = ? '
            'ORDER BY counter, batch_no', (report_date,),
        ).fetchall()
        return [
            ReportRow(
                report_date=row['report_date'],
                counter=row['counter'],
                batch_no=row['batch_no'],
                value=row['value'],
                receipt_id=row['receipt_id'],
                version=row['version'],
                generated_at=row['generated_at'],
            )
            for row in rows
        ]

    # -- row helpers ---------------------------------------------------

    @staticmethod
    def _same_identity(row, envelope):
        if (row.counter, row.batch_no, row.kind) != (
                envelope.counter, envelope.batch_no, envelope.kind):
            raise EnvelopeError(
                f'message id {envelope.message_id!r} was already received '
                f'for {row.counter!r}/{row.batch_no!r}',
            )

    @staticmethod
    def _message_row_from(row):
        return MessageRecord(
            message_id=row['message_id'],
            counter=row['counter'],
            batch_no=row['batch_no'],
            kind=MessageKind(row['kind']),
            status=MessageStatus(row['status']),
            acknowledged=bool(row['acknowledged']),
            deliveries=row['deliveries'],
            duplicate_of=row['duplicate_of'],
            detail=row['detail'],
            received_at=row['received_at'],
            posted_at=row['posted_at'],
        )

    @staticmethod
    def _receipt_row_from(row):
        if row is None:
            return None
        return Receipt(
            counter=row['counter'],
            batch_no=row['batch_no'],
            receipt_id=row['receipt_id'],
            value=row['value'],
            version=row['version'],
            posted_at=row['posted_at'],
            updated_at=row['updated_at'],
        )

    @staticmethod
    def _document_row(row):
        if row is None:
            return None
        return Document(
            counter=row['counter'],
            batch_no=row['batch_no'],
            value=row['value'],
            receipt_id=row['receipt_id'],
            version=row['version'],
            updated_at=row['updated_at'],
        )

    def _receipt_result(self, conn, counter, batch_no):
        return self._receipt_row_from(
            self._receipt_row(conn, counter, batch_no))

    @staticmethod
    def _receipt_row(conn, counter, batch_no):
        row = conn.execute(
            'SELECT * FROM receipts WHERE counter = ? AND batch_no = ?',
            (counter, batch_no),
        ).fetchone()
        return row

    @staticmethod
    def _message_row(conn, message_id):
        row = conn.execute(
            'SELECT * FROM messages WHERE message_id = ?', (message_id,),
        ).fetchone()
        return Ledger._message_row_from(row)
