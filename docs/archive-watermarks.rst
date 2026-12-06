Subscription Archive Watermarks
===============================

A subscription archive can use :mod:`feedparser.archive` to maintain a
catalog, revisions, scan receipts, and incremental watermarks.  Watermarks
come from *confirmed scan coverage*.  Entry dates never advance a
watermark; they only verify the version of an individual entry.

Why entry dates are insufficient
--------------------------------

The deprecated ``updated`` to ``published`` fallback makes
``entry.get('updated')`` return a value for entries that never declared an
update.  An archive that advances a watermark from that value will skip
entries whose real update arrives with an earlier date.

Use :func:`feedparser.archive.read_entry_update` to classify each entry:

*   ``UpdatedProvenance.EXPLICIT`` -- the feed declared an update.
*   ``UpdatedProvenance.PUBLISHED_FALLBACK`` -- only ``published`` exists;
    the date proves nothing about an update.
*   ``UpdatedProvenance.NONE`` -- no date at all.

Migration
---------

:func:`feedparser.archive.migrate_archive` imports existing catalog rows,
keeps each row and its legacy date as version evidence, and attributes
rows against locally stored raw pages.  A legacy row whose stored date
matches an explicit ``updated`` is confirmed in place.  If the legacy date
differs, the row stays pending review until a scan provides explicit
evidence.  No legacy row is deleted, and each retains its legacy payload.

An old watermark is recorded as ``distorted`` and is never used as the
next increment start.

Scan receipts
-------------

Every round is recorded as a :class:`~feedparser.archive.ScanReceipt`
containing:

*   the source and the round's start and end timestamps;
*   every received segment with its fetch time, digest, entry IDs, and
    persisted observation evidence;
*   the tail page that actually arrived;
*   the missing page ranges and the contiguous confirmed prefix.

A segment counts toward coverage only after :meth:`verify_segment` confirms
its digest.  With a gap, the watermark advances only to the earliest fetch
time in the contiguous, confirmed prefix.  It never skips over a missing
page.

Restart behavior
----------------

Receipts and observations are serialized, so after a restart:

*   ``archive.receipt(round_id)`` reports both the confirmed pages and the
    missing ranges;
*   ``archive.verify_segment(round_id, page)`` re-verifies a page without
    any in-memory cache;
*   ``archive.resume_round(round_id, tail_page=...)`` reopens the round and
    keeps every previously received segment.

Read-only views
---------------

``archive.issue_view(label)`` freezes the rows and watermark at issuance.
The view is immutable; later observations create revisions in the live
archive but never change an issued view.

Revisions
---------

An explicit ``updated`` that differs from the current revision creates a
new revision, even if the date is earlier than an old watermark.  The
previous revision remains available.  Re-sending the same entry with the
same title and content does not create a revision.  A plain ``published``
date is kept as unverified evidence unless the same entry later supplies an
explicit update.
