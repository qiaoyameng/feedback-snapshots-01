====================================================
 Counter-scoped backfill settlement
====================================================

A backfill stream carries two kinds of document for the same batch:

* a **main document** that states the value of a batch,
* a **correction** that amends a batch which may have arrived already or
  may still be on its way.

Batch numbers are only unique inside one counter.  Counter ``甲`` and
counter ``乙`` may both use batch number ``M1``; they are different
batches with different receipts.  Every lookup therefore uses the pair
``(counter, batch_no)``.

Using the ledger
================

.. code-block:: python

    from backfill import Envelope, Ledger

    with Ledger('state.sqlite') as ledger:
        ledger.receive(Envelope('MSG-B1', '乙', 'M1', 'main', value=6))
        ledger.receive(Envelope('MSG-A1', '甲', 'M1', 'main', value=4))
        ledger.receive(Envelope('MSG-A2', '甲', 'M1', 'correction', value=5))

        assert ledger.fact('乙', 'M1').value == 6
        assert ledger.fact('甲', 'M1').value == 5

A transport acknowledgement is recorded separately from posting.  Call
:meth:`Ledger.record_transport_ack` when the broker confirms receipt, and
:meth:`Ledger.receive` when the document is handed to the ledger.

States
======

Every message is in exactly one of these states:

``ack_only``
    The transport acknowledged it, but it has not been posted.  This is
    also the state of a main document that arrived after another main
    document had already settled the same counter and batch.

``awaiting_pair``
    A correction whose main document has not arrived.  It is kept in
    arrival order and applied, once, when the main document arrives.

``posted``
    Its value is part of the counter's posted business record.

``Ledger.receive`` returns an :class:`~backfill.IngestResult` describing
whether this call changed the record, whether it was a duplicate, and how
many waiting corrections were paired.

Duplicate delivery
==================

The message id is the identity of a transmission, so redelivering the same
message id never applies it twice: the second delivery is recorded as a
duplicate, its delivery count grows, and the receipt keeps the value and
version it already had.

An interruption between posting and the transport acknowledgement is
modelled with ``acknowledge=False``.  The document is posted, the ack is
not recorded, and redelivering the same message completes the ack without
re-applying the correction.

Receipts and reports
====================

Each ``(counter, batch_no)`` has exactly one receipt,
:meth:`Ledger.receipt`, which carries the current value and a version that
increases with every applied document.

:meth:`Ledger.issue_daily` snapshots the receipts of a date into
:class:`~backfill.ReportRow` rows.  Re-issuing the same date returns the
original rows unchanged, and later corrections do not alter a report that
was already issued.  :meth:`Ledger.daily_report` reads a report back.

Audit
=====

:meth:`Ledger.message` returns the state of one message;
:meth:`Ledger.messages` filters by counter and batch number, and
:meth:`Ledger.awaiting_pair` lists corrections that still wait for their
main document.  :meth:`Ledger.events` is an append-only trail of
``transport_ack``, ``main_posted``, ``correction_posted``,
``awaiting_pair``, ``paired`` and ``duplicate`` events.  The same state can
be inspected directly with any SQLite client.

Command line
============

.. code-block:: console

    $ python -m backfill --db state.sqlite receive \
        --message-id MSG-A2 --counter 甲 --batch-no M1 \
        --kind correction --value 5
    $ python -m backfill --db state.sqlite fact --counter 甲 --batch-no M1
    $ python -m backfill --db state.sqlite audit --message-id MSG-A2
