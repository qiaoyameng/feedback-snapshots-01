Archive batch receipts
======================

``gcsfs.archive_batch`` implements the small layer between a generation-scoped
archive index and GCS byte-range reads.  It is intended for workflows where one
department only ever needs a few kilobytes of a large immutable daily archive.

Generation-scoped index
-----------------------

An index is valid for exactly one object generation.  ``GenerationIndex``
accepts half-open ``[start, end)`` ranges, the inclusive ``"start-end"`` string
form, and ``offset``/``length`` mappings::

    from gcsfs.archive_batch import GenerationIndex

    index = GenerationIndex.from_dict({
        "generation": 123456789,
        "object": "bucket/daily.csv",
        "entries": {
            "sales": {"ranges": [[0, 4096], [8192, 12288]]},
        },
    })

Each entry (normally a department) carries its own approved byte ranges.  Ranges
for one entry are never used to answer another entry.

Submissions and receipts
------------------------

``ArchiveBatch`` reads only the approved ranges and returns a
``SubmissionReceipt``.  The status values are:

``complete``
    The index matched the requested generation, the bounded reads succeeded,
    and the receipt lists the confirmed records and ranges.

``pending``
    The result is not final.  A missing index, an index for another generation,
    a missing body generation, or a handover record not yet readable all keep
    the submission pending.  A stale index is named in ``index_generation`` so
    the follow-up can say exactly which index was received.

``partial``
    Records were delivered up to a page limit.  ``metadata["cursor"]`` points at
    the next record so the same issuance can continue.

``failed``
    The read itself failed, including a server that ignored ``Range``.  The
    whole object is never downloaded: a non-206 response is closed before its
    body is read and reported as ``bounded_read_failed``.

::

    from gcsfs.archive_batch import ArchiveBatch, Submission

    batch = ArchiveBatch(source, index=index, byte_budget=32 * 1024)
    receipt = await batch.submit(
        Submission(
            "ticket-1", "bucket/daily.csv", 123456789, scope="sales",
            csv_options={"header": True},
        )
    )

Receipt documents are JSON-serialisable and can be reopened::

    document = batch.document()
    # {"objects": {...}, "receipts": [...], "unresolved": [...]}

Two issuances over shared bytes
-------------------------------

``ArchiveOrder`` has a ``delivery`` mode.  ``"record"`` keeps the archive's
original record order; ``"handover"`` follows the explicit original-id list on
the handover sheet.  Orders sharing a ``claim`` may confirm the same original
record, but a byte range already claimed by another order is not claimed twice.

CSV boundaries
--------------

A record is emitted only when it is enclosed by record terminators on bytes
that were actually read.  A quoted newline does not split a record.  Two
contiguous approved ranges may jointly complete a record, but a record is never
assembled across a gap: the bytes in the gap belong to another entry.  When a
transfer stops in the middle of a record, that fragment becomes confirmable
only when a later round supplies the rest.
