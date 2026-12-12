"""Booking intake migration built on top of the local Huey checkout.

The application models the upgrade from directory-based collection bookings to
stable data-source identifiers.  The story has three queued Huey tasks:

* a legacy task whose directory still means warehouse A,
* a legacy task whose directory was reassigned from A to B after the booking,
* a new-format task that names warehouse B directly.

Only the first and third can be processed accurately; the second must be held
for manual evidence until the original binding is supplied.

See ``booking_intake/README.md`` for the rules and the demo walkthrough.
"""

from booking_intake.intake import BookingIntake
from booking_intake.legacy import LegacyReceiver
from booking_intake.ledger import Ledger
from booking_intake.store import Store
from booking_intake.resolve import Resolution
from booking_intake.resolve import resolve_booking

__all__ = ['BookingIntake', 'LegacyReceiver', 'Ledger', 'Store',
           'Resolution', 'resolve_booking']
