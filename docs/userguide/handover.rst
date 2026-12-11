.. _handover-ledger:

==========================================
 Two-route subscription handover ledger
==========================================

When a subscription moves from an old route to a new one, the same
business revision can arrive on both routes.  The two sides only agree
after the fact: a route receipt records that a transport handed over a
signature, while business acceptance records that the receiver actually
took the revision.

:mod:`kombu.handover` keeps those facts apart so both routes can be
drained safely during the transition.

.. versionadded:: 5.7.0

.. code-block:: python

    from kombu.handover import (
        CoverageManifest, HandoverLedger, HandoverReceiver,
    )

    ledger = HandoverLedger('/var/lib/app/handover.sqlite')
    receiver = HandoverReceiver(ledger)

    receiver.receive_from_new('new-3', '甲', 3, {'amount': 30})
    receiver.receive_from_old('old-3', '甲', 3, {'amount': 30})

    ledger.apply_manifest(CoverageManifest(
        'month-end', revision=1, covered={'甲': 3}))

    receiver.receive_from_old('old-2', '甲', 2)   # covered, not settled
    receiver.receive_from_old('old-4', '乙', 4)   # not covered, settled

Rules the ledger enforces:

- A route delivery is keyed by ``(route, signature)``.  Replaying the
  same signature after a restart is idempotent; it never settles the
  revision twice.
- A revision settles once per ``(party, version)``.  The second route
  still records its own real delivery, but the business receiver sees the
  revision only once.
- A coverage manifest is a *per party* barrier bounded by version.  A
  party the manifest never mentions, or a version above the covered
  bound, is still delivered.  Seeing a barrier never stops either route.
- An ACK is transport bookkeeping.  It does not cover, settle, or
  retract a revision.
- A revision leaves the current result only when a later manifest
  explicitly lists it as retracted.  The settlement row is kept for
  history and marked withdrawn.
- Confirmed positions record the closed range, ``range_start`` to
  ``range_end``, and point back to the delivery that produced them.

Durability
==========

Pass a filesystem path to :class:`~kombu.handover.HandoverLedger` to
survive a restart.  Every signature is committed as it is recorded, so a
crash can lose at most the item currently in flight.  Re-open the same
path and both the new route's registered signature and the old route's
unregistered one behave as expected: the old route can replay its
signature and the revision still settles only once.

The confirmation account
========================

:meth:`~kombu.handover.HandoverLedger.statement` returns the whole
account as plain data: manifests, route deliveries, business
settlements, the current result per party, per-route checkpoints, ACKs,
and retractions.  ``current_result()`` maps each party to the revision
currently selected and the actual delivery it came from.
