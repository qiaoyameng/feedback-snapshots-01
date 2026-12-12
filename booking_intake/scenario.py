"""Scenario building and the command-line demo.

The demo builds the upgrade world described by the task, runs the intake with
an old-receiver rollback in between, and writes a JSON digest of what
happened.
"""

import argparse
import datetime
import json

from booking_intake import tasks
from booking_intake.intake import BookingIntake
from booking_intake.legacy import LegacyReceiver
from booking_intake.ledger import Ledger
from booking_intake.store import Store


# Generations model a directory's binding history.  A booking records the
# generation that was in force when it was agreed; a directory binding records
# the generation at which the directory started pointing at its source.
BOOKED = 1          # binding in force when the bookings were agreed
REASSIGNED = 2      # later rebinding that moved OLD-DIR from A to B

AGREED = {
    'BK-1': datetime.datetime(2026, 12, 13, 1, 0),
    'BK-2': datetime.datetime(2026, 12, 13, 2, 0),
    'BK-3': datetime.datetime(2026, 12, 13, 3, 0),
}


def add_request(collection, store, request_id, booking_no, fmt, raw_arg,
                eta, seq):
    """Record a request and put its matching task into the schedule."""
    store.add_request(request_id, booking_no, fmt, raw_arg, eta, seq)
    collection.schedule(fmt, raw_arg, eta, request_id)


def build_world(collection, store=None):
    """Build the three-task upgrade world on the given queue and store."""
    store = store or Store()
    # OLD-A-DIR -> A at generation 1 and never moved: the first legacy task
    # still means what it meant when the booking was agreed.
    store.bind_directory('OLD-A-DIR', 'A', BOOKED)
    # OLD-DIR originally pointed at A, then was reassigned to B after the
    # bookings were agreed.  The reassignment discarded the earlier binding
    # record, so nothing on the live system proves what OLD-DIR meant when the
    # second booking was made.
    store.bind_directory('OLD-DIR', 'A', BOOKED, retain_history=False)
    store.bind_directory('OLD-DIR', 'B', REASSIGNED, retain_history=False)

    # Agreed bookings, deliberately inserted out of due order.
    store.add_booking('BK-3', 'third', 'OLD-B-DIR', BOOKED, AGREED['BK-3'],
                      quantity=3)
    store.add_booking('BK-1', 'first', 'OLD-A-DIR', BOOKED, AGREED['BK-1'],
                      quantity=1)
    store.add_booking('BK-2', 'second', 'OLD-DIR', BOOKED, AGREED['BK-2'],
                      quantity=2)

    # Overnight Huey tasks, queued ahead of their agreed due times.
    add_request(collection, store, 'T-1', 'BK-1', 'legacy', 'OLD-A-DIR',
                AGREED['BK-1'], seq=1)
    add_request(collection, store, 'T-2', 'BK-2', 'legacy', 'OLD-DIR',
                AGREED['BK-2'], seq=2)
    add_request(collection, store, 'T-3', 'BK-3', 'source', 'B',
                AGREED['BK-3'], seq=3)
    _drain_to_schedule(collection.huey)
    return store


def seed_erroneous_collection(huey, store):
    """Reproduce the earlier bug for the reassigned legacy booking.

    Before this upgrade the second legacy task was collected from the
    warehouse the directory had just been reassigned to.  A receipt was
    recorded.  The upgrade must not treat that as a lawful receipt.
    """
    ledger = Ledger(store)
    return LegacyReceiver(store, ledger).record_erroneous_collection(
        'BK-2', 'B', 2)


def _drain_to_schedule(huey):
    """Move queued tasks into the schedule without executing them."""
    peak = datetime.datetime(2000, 1, 1)
    while huey.pending_count():
        task = huey.dequeue()
        huey.execute(task, timestamp=peak)


class Upgrade(object):
    """One upgrade pass: run intake, optionally roll back and re-run."""

    def __init__(self, huey, store):
        self.huey = huey
        self.store = store
        self.ledger = Ledger(store)
        self.intake = BookingIntake(huey, store, self.ledger)
        self.legacy = LegacyReceiver(store, self.ledger)

    def run_intake(self):
        return self.intake.new_report()

    def rollback_and_resend(self):
        """Re-send through the old receiver, then upgrade again."""
        return self.legacy.resend_unsettled()

    def status(self, booking_no):
        return self.intake.legacy_status(booking_no)

    def snapshot(self):
        out = {}
        for booking in self.store.bookings():
            no = booking['booking_no']
            request = self.store.request_for_booking(no)
            receipt = self.store.receipt_for(no)
            out[no] = {
                'legacy_status': self.status(no),
                'receipt_source': receipt['source_id'] if receipt else None,
                'received': self.store.received_count(no),
                'eta': request['eta'],
                'raw_arg': request['raw_arg'],
                'request_state': request['state']}
        return out


def run_demo():
    huey, collection = tasks.create_huey()
    store = build_world(collection)
    prior = seed_erroneous_collection(huey, store)
    upgrade = Upgrade(huey, store)

    first = upgrade.run_intake()
    resent = upgrade.rollback_and_resend()
    second = upgrade.run_intake()

    return {
        'prior_erroneous_receipt': bool(prior),
        'first_upgrade': first,
        'rollback_resent': resent,
        'second_upgrade': second,
        'bookings': upgrade.snapshot(),
        'events': store.events()}


def main(argv=None):
    parser = argparse.ArgumentParser(prog='booking_intake')
    parser.add_argument('command', choices=('demo',))
    parser.add_argument('--output', default=None)
    args = parser.parse_args(argv)

    if args.command == 'demo':
        result = run_demo()
        text = json.dumps(result, ensure_ascii=False, indent=2,
                          sort_keys=True)
        if args.output:
            with open(args.output, 'w') as fh:
                fh.write(text + '\n')
        else:
            print(text)
        return 0
    return 2
