"""The legacy receiver.

After an upgrade the application may be rolled back to the old receiver and
then upgraded once more.  The old receiver does not know about stable
identifiers; it re-sends collection tasks by booking number.  This module
models the bits the upgrade has to stay compatible with:

* it looks up status by booking number only (never by source id),
* it re-sends every booking that is not *already settled*, and
* it never touches the booking's original eta or directory.
"""


class LegacyReceiver(object):
    def __init__(self, store, ledger):
        self.store = store
        self.ledger = ledger

    def record_erroneous_collection(self, booking_no, source_id, quantity):
        """Reproduce the earlier bug: a legacy task collected from the wrong
        (reassigned) warehouse and recorded a receipt.

        The pre-upgrade implementation did not mark this receipt unlawful.
        It is recorded as unlawful here so the upgrade can tell history from
        a lawful receipt.
        """
        receipt_id = '%s-%s-bad' % (booking_no, source_id)
        return self.store.record_receipt(receipt_id, booking_no, source_id,
                                         quantity, lawful=False)

    def status(self, booking_no):
        booking = self.store.booking(booking_no)
        if booking is None:
            return None
        return {
            'booking_no': booking_no,
            'directory': booking['legacy_directory'],
            'eta': booking['agreed_eta'],
            'received': self.ledger.received(booking_no)}

    def resend_unsettled(self):
        """Re-send every booking that has no lawful receipt yet.

        Settled bookings are left alone.  Each re-sent booking keeps its
        original due time and original directory argument.
        """
        resent = []
        for booking in self.store.bookings():
            if self.ledger.has_receipt(booking['booking_no']):
                continue
            request = self.store.request_for_booking(booking['booking_no'])
            if request is None:
                continue
            # Mirror the original request: no eta/argument rewriting.
            self.store.set_request_state(request['request_id'], 'queued')
            resent.append(request['request_id'])
        return resent
