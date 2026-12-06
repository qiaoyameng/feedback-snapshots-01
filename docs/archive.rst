Replayable Archive
##################

A feed is a sequence of observations, not an authoritative ledger.  Items can
change revisions, disappear from one response, be withdrawn, and be republished
under a new generation.  ``feedparser.archive`` keeps those observations and
the supplier's signed receipts in an append-only log, then projects the current
entry, the full revision history, the evidence that is still insufficient, and
where each retraction points.

..  code-block:: pycon

    >>> from feedparser import archive
    >>> store = archive.Archive({"supplier.example": b"signing-key"})
    >>> store.record_feed(raw_rss, origin="https://example.org/feed/rss")
    >>> store.record_receipt(signed_identity_receipt)
    True
    >>> snapshot = store.snapshot()
    >>> snapshot["current"][0]["work_id"]
    'A'
    >>> store.open("A")["revisions"][0]["status"]
    'historic'

Merging entries
===============

The archive never merges on a public link alone.  Two entries with the same
``link`` can be different works, and a link can be reused by a later
publication.  A signed ``identity`` receipt names an explicit crosswalk, such
as ``rss r1`` and ``atom a1`` for work ``A``.  Only entries named in that
crosswalk are merged.  An entry that has not been named stays separate and is
listed under ``unresolved`` with reason ``no_signed_identity``.

This also means an Atom entry that arrives before its crosswalk is kept as a
provisional work.  When the receipt arrives, the provisional item is merged
into the named work; unrelated entries that share the same link remain
separate.

Revisions and generations
=========================

Entries may carry archival metadata in the
``urn:feedparser:archive:1`` namespace (conventionally ``fparchive``):

..  code-block:: xml

    <fparchive:generation>2</fparchive:generation>
    <fparchive:revision>3</fparchive:revision>

A revision is one version of a work within a publication generation.  A
publisher that withdraws a work and publishes it again starts a new
generation.  The projected current entry is the highest non-withdrawn
generation and its highest revision.

Every observed revision is retained with its publication timestamp, content
digest, source identifiers, and the feed origin it was seen in.  The archive
computes a digest from the title and content when the feed does not supply
``fparchive:digest``.

Retractions
===========

A retraction is proven only by a supplier-signed ``retraction`` receipt that
names the work and its target generation, revision, and publication time.  An
item missing from one response is merely an observation that it was absent;
it never retracts a work.

A receipt that names a work the archive has not identified yet is kept as
``pending_identity``.  Once the crosswalk arrives, it applies normally.

Retraction receipts are de-duplicated by supplier event identity.  A late
duplicate of the same retraction is retained as another receipt for the same
event and does not withdraw a later generation.  A ``publication`` receipt can
explicitly supersede a retraction when it names that event and a later
generation.

Receipts
========

Receipts are dictionaries with ``supplier``, ``receipt_id``, ``kind``,
``payload``, and ``signature``.  ``kind`` is ``identity``, ``retraction``, or
``publication``.  ``feedparser.archive.sign_receipt()`` produces an
HMAC-SHA256 signature over a canonical serialization of the receipt body.  A
receipt with an unknown supplier or a bad signature is kept as evidence that
is insufficient to change the projected archive.

Replay
======

The ingestion log contains the raw feed bytes and the signed receipts in the
order they arrived.  ``Archive.replay()`` rebuilds the archive without any
network access.  Because the projection is evidence-based and order
independent, an archive that first sees a publication and then its retraction
confirms the same facts as one that receives a late retraction before the
corresponding early evidence.

Reporting
=========

``Archive.report()`` returns a four-part view of the archive:

* ``current`` is the entry that is live now for each work.
* ``complete_revision_history`` is every revision ever observed, including
  retracted and withdrawn ones.
* ``insufficient_evidence`` lists entries that are not merged, receipts whose
  signature could not be verified, works without revision metadata, and
  retractions that do not yet name a known work.
* ``retraction_targets`` lists each retraction event, the exact generation,
  revision, and publication time it targets, and whether a later publication
  superseded it.

``Archive.open()`` returns one work with its full history, while
``Archive.open_source()`` resolves a work from an RSS or Atom identifier.

