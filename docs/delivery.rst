Batch delivery verification
===========================

``msgpack.delivery`` verifies the delivery of interleaved batch events in a
single MessagePack stream.  It does not change the MessagePack format; each
event is an ordinary MessagePack map.

Events
------

``dict``
    ``{"type": "dict", "device": ..., "batch": ..., "version": int, "fields": [...]}``

``row``
    ``{"type": "row", "device": ..., "batch": ..., "row": int,
    "dict": version, "values": [...]}``

    A row may use ``"columns": [...]`` instead of ``"dict"``.

``seal``
    ``{"type": "seal", "device": ..., "batch": ..., "rows": int,
    "digest": bytes}``

Identity
--------

A batch is ``(device, batch)``.  Dictionary versions are scoped to their batch,
so the same version number in another batch cannot resolve a row.  A row
identity is ``(device, batch, row)`` and a resend only counts as a duplicate if
its decoded value digest matches; a changed value is a conflict and is never
published.  The same value in a different physical encoding remains a
duplicate, while both raw digests and byte spans are kept.

Confirmation
------------

Each batch confirms on its own once a legal seal arrives and rows ``0..rows-1``
are present exactly once, resolved against its own dictionary or inline
columns, with no conflicts and a matching optional digest.  An older incomplete
batch never delays it.  :meth:`DeliveryEngine.status` reports the exact missing
row ranges, missing dictionary versions, unresolved rows and conflicts.

Usage
-----

.. code-block:: python

    from msgpack.delivery import DeliveryEngine

    engine = DeliveryEngine()
    engine.feed(chunk)
    for processed in engine.process():
        for receipt in processed.confirmations:
            publish(receipt)

    cursor = engine.cursor       # exact position after the last event
    engine.end_of_stream()       # records any truncated tail
    engine.resume(cursor)        # reconnect at the last consumed position
    engine.feed(next_chunk, cursor=cursor)

``resume()`` refuses any position other than the last consumed offset.
:attr:`DeliveryEngine.pending_input` is the byte count of a truncated event that
has not been consumed.

Bounds
------

Row values are never buffered.  Pending row fingerprints and retained receipts
are each capped at 64 MiB by default (``max_pending_bytes`` and
``max_receipt_bytes``).  An event that would exceed a cap raises
``CapacityError`` before any of its state is recorded, so unknown rows cannot be
accumulated without limit.
