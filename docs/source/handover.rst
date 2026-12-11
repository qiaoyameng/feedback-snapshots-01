Archive handover with pinned generations
=========================================

This note is for taking over an object-archive batch that stopped midway.  It
uses a small offline sample so the handover can be checked on a laptop, without
credentials or a live bucket:

.. code-block:: bash

   python -m gcsfs.tests.handover_sample
   python -m pytest -q --noconftest gcsfs/tests/test_handover_sample.py
The sample keeps a versioned source that records every attempted read and a
work directory holding one product plus one receipt per claimed object.  It
models two rules that the sample is there to make explicit.

Pinned reads
------------

A claim is pinned to the generation it was created against.  Every read on
behalf of the old batch -- verifying a landed prefix, resuming, retrying a
range -- carries ``generation=N`` (or the equivalent ``path#N``).  A newer
generation is only visible through a separate read made for the daily current
generation; that read is labelled as such and never writes into the old
product or advances its receipt.

``GCSFile`` follows the same rule.  Opening a handle with a generation pins the
``info()`` lookup, and ranged reads made through the handle (including
background prefetch) now carry the same generation, so a rewrite between blocks
cannot mix two object versions into one read.

Product before receipt
----------------------

Each block is appended to the product and fsynced before the receipt records
the new ``committed_bytes``.  A crash can therefore leave the product ahead of
the receipt, never a receipt for bytes that did not land.  Reopening:

1. reads the product length;
2. re-reads the landed prefix from the pinned generation to verify it;
3. resumes at the verified length, so already-landed bytes are not fetched
   again;
4. writes the product first and the receipt second, then marks the claim
   ``settled`` with the product's SHA-256.

If the pinned generation is no longer retained, the prefix is kept but cannot
be re-derived.  The receipt moves to ``pending-generation-missing``, keeps the
landed byte count, and records the unread tail as an exact range.  It is not
rewritten from the newer generation.

The A/B sample
--------------

The sample builds these two claims:

.. list-table:: Sample state
   :widths: 8 10 24 30
   :header-rows: 1

   * - Object
     - Pinned generation
     - Landed before handover
     - Source / listing state
   * - ``A/A1``
     - 7
     - 4096 B of 8192 B; receipt says 0
     - Generation 7 is still readable; listing is complete
   * - ``B/B1``
     - 3
     - 1024 B of 2048 B; receipt says 0
     - Only generation 4 is readable; listing has only page 1

A1
~~

``A1`` is read from the pinned generation only.  The 4096-byte landed prefix is
verified with one ``[0,4096)`` read, and exactly one new read fetches
``[4096,8192)``.  The settled product is 8192 bytes, matches generation 7, and
its SHA-256 is recorded in the receipt.  Reopening finds the existing product
and the settled receipt, so it issues no A1 reads and creates no second
product.

B1
~~

The landed 1024-byte prefix is kept.  The verification read of ``[0,1024)``
against generation 3 fails with ``generation-unavailable``; the resume read of
``[1024,2048)`` fails the same way.  The receipt stays
``pending-generation-missing`` with ``missing_ranges=[[1024,2048)]``.  The
product is not extended with generation-4 bytes.

A routine read of ``B/B1`` does succeed, but it is a ``daily-current`` read of
generation 4.  It is reported separately, is marked
``settled_into_old_batch=False``, and leaves the generation-3 receipt and its
1024-byte commitment untouched.

B listing coverage
~~~~~~~~~~~~~~~~~~

Only B's first listing page was kept (``next_page_token="page-2"``).  The
receipt therefore also carries ``unknown_coverage``:
``B/page-after-page-2`` (objects not listed yet) and ``B/B2: body not held``
(listed but not claimed).  These remain after the handover and after reopening,
so the unchecked B range can still be reconciled separately.

What the sample reports
-----------------------

The report is line-oriented and stable, so it can be pasted into a handover
note.  It shows:

* before/after product bytes, receipt bytes, and status for A1 and B1;
* every read with purpose, object, generation, byte range, and outcome;
* the separate daily-current read and its generation;
* the product list and the reopen result.

Re-running the sample from an empty directory produces the same report.  The
tests in ``gcsfs/tests/test_handover_sample.py`` assert the exact A1 ranges, the
untouched B1 prefix, the generation-3 failures, the generation-4 daily read,
the B coverage gaps, and that reopening settles A1 without another read.
