"""SQLite persistence for booking intake state.

Three kinds of facts are kept separate:

``bookings``
    What was agreed when the booking was made: the label, the original inbox
    directory, the booking generation and the agreed due time (eta).  These
    are immutable; both the legacy status exit and every later upgrade read
    them.

``directory_bindings`` / ``directory_history``
    Where an inbox directory points *now*, and where it pointed at each
    generation.  A directory can be reassigned, which is the trap a legacy
    task can fall into.

``requests`` / ``receipts`` / ``received``
    The queued collection requests, the receipts they produced, and the
    received quantity.  A *lawful* receipt is the proof that a booking was
    collected; it is what makes a second upgrade idempotent.  Receipts
    recorded by an earlier buggy run are kept as history but marked unlawful,
    so they neither settle a booking nor leak into the status count.
"""

import datetime
import sqlite3


SCHEMA = (
    """create table if not exists bookings (
        booking_no text primary key,
        label text not null,
        legacy_directory text not null,
        generation integer not null,
        quantity integer not null default 1,
        agreed_eta text not null
    )""",
    """create table if not exists directory_bindings (
        directory text primary key,
        source_id text not null,
        generation integer not null
    )""",
    """create table if not exists directory_history (
        directory text not null,
        source_id text not null,
        generation integer not null,
        primary key (directory, generation)
    )""",
    """create table if not exists requests (
        request_id text primary key,
        booking_no text not null,
        format text not null,
        raw_arg text not null,
        eta text not null,
        seq integer not null,
        state text not null default 'queued'
    )""",
    """create table if not exists receipts (
        receipt_id text primary key,
        booking_no text not null,
        source_id text not null,
        quantity integer not null,
        lawful integer not null default 1,
        created_at text not null,
        unique (receipt_id)
    )""",
    """create table if not exists received (
        booking_no text primary key,
        quantity integer not null
    )""",
    """create table if not exists events (
        id integer primary key autoincrement,
        kind text not null,
        booking_no text,
        detail text not null,
        created_at text not null
    )""",
)


def iso(value):
    return value.isoformat()


def parse_iso(value):
    return datetime.datetime.fromisoformat(value)


def now_iso():
    return iso(datetime.datetime.now())


class Store(object):
    def __init__(self, filename=':memory:'):
        self.conn = sqlite3.connect(filename, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        for statement in SCHEMA:
            self.conn.execute(statement)

    def close(self):
        self.conn.close()

    def reset(self):
        for table in ('bookings', 'directory_bindings', 'directory_history',
                      'requests', 'receipts', 'received', 'events'):
            self.conn.execute('delete from %s' % table)

    # -- setup ------------------------------------------------------------

    def add_booking(self, booking_no, label, legacy_directory, generation,
                    agreed_eta, quantity=1):
        self.conn.execute(
            'insert into bookings (booking_no, label, legacy_directory, '
            'generation, quantity, agreed_eta) values (?, ?, ?, ?, ?, ?)',
            (booking_no, label, legacy_directory, generation, quantity,
             iso(agreed_eta)))

    def bind_directory(self, directory, source_id, generation,
                       retain_history=True):
        """Record the binding that is current at the given generation.

        :param bool retain_history: when False, the previous binding is not
            kept as evidence.  Reassigning a directory may discard the record
            of where it pointed before, which is what leaves a legacy task
            without proof of its original source.
        """
        self.conn.execute(
            'insert or replace into directory_bindings '
            '(directory, source_id, generation) values (?, ?, ?)',
            (directory, source_id, generation))
        if retain_history:
            self.conn.execute(
                'insert or ignore into directory_history '
                '(directory, source_id, generation) values (?, ?, ?)',
                (directory, source_id, generation))

    def add_request(self, request_id, booking_no, format, raw_arg, eta, seq,
                    state='queued'):
        self.conn.execute(
            'insert into requests (request_id, booking_no, format, raw_arg, '
            'eta, seq, state) values (?, ?, ?, ?, ?, ?, ?)',
            (request_id, booking_no, format, raw_arg, iso(eta), seq, state))

    # -- reads ------------------------------------------------------------

    def booking(self, booking_no):
        row = self.conn.execute(
            'select * from bookings where booking_no = ?',
            (booking_no,)).fetchone()
        return dict(row) if row else None

    def bookings(self):
        return [dict(r) for r in self.conn.execute(
            'select * from bookings order by agreed_eta, booking_no')]

    def requests(self):
        return [dict(r) for r in self.conn.execute(
            'select * from requests order by seq')]

    def request(self, request_id):
        row = self.conn.execute(
            'select * from requests where request_id = ?',
            (request_id,)).fetchone()
        return dict(row) if row else None

    def request_for_booking(self, booking_no):
        row = self.conn.execute(
            'select * from requests where booking_no = ? order by seq limit 1',
            (booking_no,)).fetchone()
        return dict(row) if row else None

    def current_source(self, directory):
        row = self.conn.execute(
            'select source_id, generation from directory_bindings '
            'where directory = ?', (directory,)).fetchone()
        return (row['source_id'], row['generation']) if row else (None, None)

    def history(self, directory):
        return [(r['generation'], r['source_id']) for r in self.conn.execute(
            'select generation, source_id from directory_history '
            'where directory = ? order by generation', (directory,))]

    def receipt_for(self, booking_no):
        row = self.conn.execute(
            'select * from receipts where booking_no = ? and lawful = 1',
            (booking_no,)).fetchone()
        return dict(row) if row else None

    def any_receipt_for(self, booking_no):
        row = self.conn.execute(
            'select * from receipts where booking_no = ? '
            'order by created_at desc limit 1', (booking_no,)).fetchone()
        return dict(row) if row else None

    def received_count(self, booking_no):
        row = self.conn.execute(
            'select quantity from received where booking_no = ?',
            (booking_no,)).fetchone()
        return row['quantity'] if row else 0

    # -- writes -----------------------------------------------------------

    def record_receipt(self, receipt_id, booking_no, source_id, quantity,
                       lawful=True):
        if self.receipt_for(booking_no) is not None:
            return False
        self.conn.execute(
            'insert or ignore into receipts (receipt_id, booking_no, source_id, '
            'quantity, lawful, created_at) values (?, ?, ?, ?, ?, ?)',
            (receipt_id, booking_no, source_id, quantity,
             1 if lawful else 0, now_iso()))
        if lawful:
            self.conn.execute(
                'insert into received (booking_no, quantity) values (?, ?) '
                'on conflict (booking_no) do update set '
                'quantity = received.quantity + excluded.quantity',
                (booking_no, quantity))
        return True

    def mark_receipts_unlawful(self, booking_no):
        """Retract every receipt recorded for this booking."""
        self.conn.execute(
            'update receipts set lawful = 0 where booking_no = ?',
            (booking_no,))

    def reset_received(self, booking_no):
        self.conn.execute(
            'delete from received where booking_no = ?', (booking_no,))

    def set_request_state(self, request_id, state):
        self.conn.execute(
            'update requests set state = ? where request_id = ?',
            (state, request_id))

    def log_event(self, kind, booking_no, detail):
        self.conn.execute(
            'insert into events (kind, booking_no, detail, created_at) '
            'values (?, ?, ?, ?)', (kind, booking_no, detail, now_iso()))

    def events(self):
        return [dict(r) for r in self.conn.execute(
            'select * from events order by id')]
