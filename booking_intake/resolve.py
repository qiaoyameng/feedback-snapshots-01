"""Resolve queued collection requests to a warehouse source.

A queued request carries either the *new* format -- a stable data-source
identifier -- or the *legacy* format, where the only argument is the inbox
directory that was used when the booking was made.

The legacy inbox directory is not a reliable pointer to a warehouse:

* It may still resolve to the binding that was in force when the booking was
  agreed.  That binding is the booking's "original meaning", and the request
  may be collected against it.
* It may have been reassigned to a different warehouse *after* the booking was
  agreed.  Whatever the directory points at now is then unrelated to the
  booking.  If the historical binding that predates the booking is still on
  record it can stand in as the original meaning; if that evidence is missing
  the request must be held for manual reconciliation.  It must never be
  collected from the directory's current (reassigned) warehouse.

The new-format request never consults the directory: the stable identifier is
authoritative and used as-is.
"""

import collections


Resolution = collections.namedtuple(
    'Resolution', ('state', 'source_id', 'reason', 'directory_generation'))

READY = 'ready'
PENDING = 'pending'


def original_binding(history, booking_generation):
    """Latest binding that predates (or coincides with) the booking."""
    eligible = [item for item in history if item[0] <= booking_generation]
    if not eligible:
        return None
    generation, source_id = max(eligible, key=lambda item: item[0])
    if generation <= 0:
        return None
    return generation, source_id


def resolve_booking(request, booking, current_source, current_generation,
                    history):
    """Return a :class:`Resolution` for a single queued request."""
    fmt = request['format']
    raw_arg = request['raw_arg']

    if fmt == 'source':
        # Stable identifier: authoritative, no directory lookup.
        return Resolution(READY, raw_arg, 'stable_source_id', None)

    if fmt != 'legacy':
        return Resolution(PENDING, None, 'unknown_request_format', None)

    # Legacy format: the single argument is an inbox directory.
    if current_source is None:
        return Resolution(PENDING, None, 'directory_unbound', None)

    booking_generation = booking['generation']
    if current_generation is not None and \
            current_generation <= booking_generation:
        # The live binding predates (or coincides with) the booking, so the
        # directory still means what it meant when the booking was agreed.
        return Resolution(READY, current_source, 'legacy_directory_original',
                          current_generation)

    # The directory has been rebound after the booking.  Prefer the binding
    # that was in force at booking time, if the evidence survives.
    corroborating = original_binding(history, booking_generation)
    if corroborating is not None:
        generation, source_id = corroborating
        return Resolution(READY, source_id, 'legacy_directory_original',
                          generation)

    # No evidence of what the directory meant when the booking was agreed.
    return Resolution(PENDING, None, 'directory_reassigned_after_booking',
                      current_generation)


def classify(request, booking, store):
    """Convenience wrapper pulling directory state from the store."""
    current_source, current_generation = store.current_source(
        request['raw_arg'])
    history = store.history(request['raw_arg'])
    return resolve_booking(request, booking, current_source,
                           current_generation, history)
