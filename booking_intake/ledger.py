"""Receipt ledger: the gate that makes repeated upgrades idempotent.

A booking is *settled* once a **lawful** receipt exists for it.  A receipt
recorded by the earlier buggy run -- e.g. the one that collected a legacy
directory from the warehouse it was later reassigned to -- is kept as history
but marked unlawful, so it neither settles the booking nor keeps a wrong
received count in the status exit.

Rules:

* ``has_receipt()`` ignores unlawful receipts.
* ``authorize()`` records exactly one lawful receipt the first time; later
  calls return the existing received count and change nothing.
"""


class Ledger(object):
    def __init__(self, store):
        self.store = store

    def has_receipt(self, booking_no):
        return self.store.receipt_for(booking_no) is not None

    def received(self, booking_no):
        return self.store.received_count(booking_no)

    def retract(self, booking_no):
        """Mark any existing receipts for the booking unlawful.

        The received count is reset: the earlier collection is not a lawful
        receipt for this booking and must not leak into status reporting.
        """
        self.store.mark_receipts_unlawful(booking_no)
        self.store.reset_received(booking_no)

    def authorize(self, booking_no, source_id, quantity):
        """Record a lawful receipt if one does not exist.

        :returns: ``(recorded, received_quantity)``.  ``recorded`` is False
        when a lawful receipt was already present, in which case the quantity
        is the previously received count and nothing changed.
        """
        if self.has_receipt(booking_no):
            return False, self.store.received_count(booking_no)
        receipt_id = '%s-%s' % (booking_no, source_id)
        self.store.record_receipt(receipt_id, booking_no, source_id, quantity,
                                  lawful=True)
        return True, self.store.received_count(booking_no)
