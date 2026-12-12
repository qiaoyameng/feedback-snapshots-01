# Booking intake upgrade

This package models the upgrade from directory-based collection bookings to
stable data-source identifiers, on top of the repository's own `huey` task
queue.

## Terminology

**Booking**
    An agreed collection.  It records the booking number, the label, the inbox
    directory that was used as the parameter when it was made, the booking
    *generation* (the directory binding in force at that time), and the agreed
    due time (eta).  Booking facts are immutable.

**Request / Huey task**
    A queued collection task.  Two shapes exist:

    * legacy -- a single positional argument, the inbox directory,
    * source -- a single positional argument, the stable source id.

    Both are scheduled at the booking's agreed eta.  The intake records the
    task id against the booking so the agreed due order is read from the
    schedule, never re-derived from insertion order.

**Directory binding**
    A mapping from an inbox directory to a source id, versioned by
    generation.  A directory can be reassigned; the reassignment may or may
    not retain the earlier binding as evidence.

**Receipt**
    Proof that a booking was actually collected.  Only a *lawful* receipt
    settles a booking.  A receipt written by the earlier buggy collection --
    e.g. the second legacy task collecting from the warehouse the directory
    was reassigned to -- is kept as history but marked unlawful.

## Resolution rules

`resolve_booking()` decides what a queued request means:

1. **New format (stable source id).** The identifier is authoritative and is
   used as-is.  The directory is not consulted.
2. **Legacy format, directory unchanged since booking.** The live binding's
   generation is at or before the booking generation, so the directory still
   means what it meant when the booking was agreed.  It is collected from
   that source.
3. **Legacy format, directory reassigned after booking.**
   * If the binding that predates the booking survives in history, that
     original source is used.
   * If that evidence is missing, the request is **held for manual
     evidence**.  It is never collected from the reassigned warehouse.
4. **Legacy format, directory unbound, or unknown format.** Held for manual
   evidence.

## Ordering

Requests are processed in the **agreed due order** (booking eta, then arrival
sequence).  The agreed order is preserved across upgrades; it is not changed
by a rollback or a re-run.

## The two exits

`BookingIntake.new_report()` -- the upgraded endpoint.  It splits requests into:

* `processable` -- old items that can still be handled accurately, and
* `needs_manual_evidence` -- old items that require a human to supply the
  missing proof.

`BookingIntake.legacy_status(booking_no)` -- the old status endpoint.  It is
keyed by **booking number only** and returns the original directory, the
original agreed eta and the actual received count.  It never keys on source id
and never rewrites the booking facts.

## Repeat upgrades and rollback

After the intake runs, the application may be rolled back to the old receiver
and upgraded once more.  `LegacyReceiver.resend_unsettled()` re-sends only
bookings that have no lawful receipt.  On the next upgrade:

* a booking that already has a lawful receipt is **not re-run** and its
  received count is **not increased**;
* a request that still cannot be attributed keeps its **original eta and raw
  argument** and remains held.

## Demo

```sh
python -m booking_intake demo --output demo-output.json
```

The demo builds the three-task world and, before the upgrade, reproduces the
earlier bug for the reassigned booking:

* `T-1` -- legacy, directory `OLD-A-DIR`, still bound to **A** since booking;
* `T-2` -- legacy, directory `OLD-DIR`, reassigned from A to **B** after the
  booking, with the earlier binding discarded -- held for evidence.  It was
  already (wrongly) collected from B once; that receipt is unlawful;
* `T-3` -- new format, stable id **B**.

It runs the intake, rolls back to the old receiver, re-sends, and upgrades
again.  The digest shows:

* `processable_count == 2`, `needs_manual_evidence_count == 1`;
* `BK-1` receives 1 item from A, `BK-3` receives 3 items from B;
* `BK-2` receives 0 despite the earlier wrong collection, and keeps its
  original eta and argument;
* the second upgrade does not change any received count.

Supplying the missing evidence (re-binding `OLD-DIR` to A at the booking
generation) lets `BK-2` then be collected exactly once from A; see
`PriorErroneousReceiptTests.test_evidence_supplied_then_processed_once`.

The same scenarios are covered by `t/unit/test_booking_intake.py`.

## Layout

* `store.py` -- SQLite persistence (bookings, bindings, requests, receipts).
* `resolve.py` -- pure resolution rules.
* `ledger.py` -- receipt gate that makes repeat upgrades idempotent.
* `intake.py` -- processing, the new report and the legacy status exit.
* `legacy.py` -- the old receiver's status / re-send behavior.
* `tasks.py` -- the two Huey collection task shapes.
* `scenario.py` -- world building, demo and CLI.
