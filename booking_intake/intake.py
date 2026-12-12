"""Booking intake service.

Queued collection work lives in the Huey schedule.  Each scheduled task is
either legacy (its argument is an inbox directory) or new (its argument is a
stable data-source identifier).

The service:

* reads the scheduled tasks and looks up each one's booking request,
* orders them by the booking's *agreed* due time (never by insertion order),
* resolves each to a warehouse source,
* applies the attributable ones, recording a receipt,
* holds the rest for manual evidence without touching eta or raw argument,
* and exposes both the upgraded endpoint and the legacy status endpoint.
"""

from booking_intake import resolve
from booking_intake.tasks import format_of


class Outcome(object):
    def __init__(self, request, resolution, applied, quantity):
        self.request = request
        self.resolution = resolution
        self.applied = applied
        self.quantity = quantity

    def as_dict(self):
        request = self.request
        return {
            'request_id': request['request_id'],
            'booking_no': request['booking_no'],
            'eta': request['eta'],
            'format': request['format'],
            'raw_arg': request['raw_arg'],
            'state': self.resolution.state,
            'source_id': self.resolution.source_id,
            'reason': self.resolution.reason,
            'applied': self.applied,
            'quantity': self.quantity}


class BookingIntake(object):
    def __init__(self, huey, store, ledger):
        self.huey = huey
        self.store = store
        self.ledger = ledger
        self.last_outcomes = []

    # -- queue access -----------------------------------------------------

    def queued_requests(self):
        """Queued requests represented in the Huey schedule, in due order.

        Tasks that fail to deserialize are skipped by ``Huey.scheduled()``
        itself.  A scheduled task without a recorded request is ignored: it
        cannot be attributed to a booking.
        """
        requests = []
        for task in self.huey.scheduled():
            request = self.store.request(task.id)
            if request is None:
                continue
            if format_of(task) != request['format']:
                # The task shape disagrees with the recorded request shape.
                # Do not guess; leave it in the schedule untouched.
                continue
            requests.append(request)
        return requests

    # -- ordering ---------------------------------------------------------

    def ordered_requests(self):
        """Requests in agreed due order, then arrival order."""
        def key(request):
            return (request['eta'], request['seq'])
        return sorted(self.queued_requests(), key=key)

    # -- processing -------------------------------------------------------

    def process(self):
        """Resolve and apply every queued request."""
        outcomes = []
        for request in self.ordered_requests():
            booking = self.store.booking(request['booking_no'])
            resolution = resolve.classify(request, booking, self.store)
            applied, quantity = self.apply(request, booking, resolution)
            outcomes.append(Outcome(request, resolution, applied, quantity))
        self.last_outcomes = [outcome.as_dict() for outcome in outcomes]
        return outcomes

    def apply(self, request, booking, resolution):
        """Apply a resolution.  Idempotent across repeated upgrades."""
        booking_no = booking['booking_no']
        if resolution.state != resolve.READY:
            # Held for manual evidence: eta and raw argument untouched.
            self.store.set_request_state(request['request_id'],
                                         'pending-evidence')
            self.store.log_event('pending', booking_no,
                                 '%s:%s' % (request['format'],
                                            request['raw_arg']))
            return False, 0

        if self.ledger.has_receipt(booking_no):
            # Lawful receipt already exists: no re-run, no extra quantity.
            self.store.set_request_state(request['request_id'],
                                         'already-received')
            self.store.log_event('replay-skipped', booking_no,
                                 request['request_id'])
            return True, self.ledger.received(booking_no)

        recorded, received = self.ledger.authorize(
            booking_no, resolution.source_id, booking['quantity'])
        self.store.set_request_state(request['request_id'], 'collected')
        self.store.log_event('collected', booking_no,
                             '%s:%s' % (resolution.source_id, received))
        return recorded, received

    # -- new endpoint -----------------------------------------------------

    def new_report(self):
        """What the upgraded endpoint returns to the intake operator."""
        processable, needs_evidence = [], []
        for outcome in self.process():
            item = outcome.as_dict()
            if outcome.resolution.state == resolve.READY:
                item['status'] = 'processable'
                processable.append(item)
            else:
                item['status'] = 'needs_manual_evidence'
                needs_evidence.append(item)
        return {
            'processable': processable,
            'needs_manual_evidence': needs_evidence,
            'processable_count': len(processable),
            'needs_manual_evidence_count': len(needs_evidence)}

    # -- old endpoint -----------------------------------------------------

    def legacy_status(self, booking_no):
        """Pre-upgrade status endpoint, keyed by booking number only."""
        booking = self.store.booking(booking_no)
        if booking is None:
            return None
        return {
            'booking_no': booking_no,
            'directory': booking['legacy_directory'],
            'eta': booking['agreed_eta'],
            'received': self.ledger.received(booking_no)}
