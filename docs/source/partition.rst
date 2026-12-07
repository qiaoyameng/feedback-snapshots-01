Partition manifests
===================

A supplier directory tree is not yet a warehouse fact partition.  Two suppliers
can deliver the same table with different directory shapes, and two physically
different paths can be one signed delivery.  ``fsspec.partition`` expands a
supplier tree into a *revisioned, replayable manifest* that keeps those cases
apart.

The module is built around three rules:

1. **The region layout is evidence, not an assumption.**  A path can be
   ``omitted`` (the legacy layout has no region directory), ``global`` (the
   directory explicitly says ``GLOBAL``), ``region`` (the directory names a
   concrete region), or ``unknown``.
2. **A source receipt decides identity.**  Two paths are the same deliverable
   only when the receipt book lists both with the same receipt number, original
   number and revision.  Identical bytes never merge two facts.
3. **A structural contradiction is quarantined.**  A receipt that says
   ``North`` over a directory that says ``South`` does not replace the row
   already archived; it waits in the pending partition.

.. code-block:: python

   import fsspec
   from fsspec.partition import PartitionManifest, ReceiptBook, expand_directory

   fs = fsspec.filesystem("memory")
   fs.pipe_file("/legacy/feed/t1@v1.csv", b"...")
   fs.pipe_file("/new/GLOBAL/t1@v1.csv", b"...")
   fs.pipe_file("/copy/t1@v1.csv", b"...")

   book = ReceiptBook(
       [
           {"path": "/legacy/feed/t1@v1.csv", "receipt": "R-LEGACY",
            "original": "t1", "revision": "v1", "region_declared": False},
           {"path": "/new/GLOBAL/t1@v1.csv", "receipt": "R-GLOBAL",
            "original": "t1", "revision": "v1", "region": "GLOBAL"},
           {"path": "/copy/t1@v1.csv", "receipt": "R-GLOBAL",
            "original": "t1", "revision": "v1", "region": "GLOBAL"},
       ]
   )

   manifest = PartitionManifest()
   manifest.append(expand_directory("/legacy", fs=fs, receipts=book, layout="legacy"))
   manifest.append(
       expand_directory(
           "/new", fs=fs, receipts=book, region_names=["North", "South"], layout="new"
       )
   )
   manifest.append(expand_directory("/copy", fs=fs, receipts=book))

   assert len(manifest.archived()) == 2  # three paths, two signed facts

Layouts
-------

``expand_directory(..., layout=...)`` controls how the directory is read:

``legacy``
   The supplier always omits the region level.  Every path is attributed
   ``omitted``.  If the receipt names a concrete region, the fact is filed in
   that region while the omission stays recorded in ``attribution``.

``new``
   The supplier always writes a region level.  ``GLOBAL`` is explicit global;
   a name in ``region_names`` is a concrete region; any other directory has
   ``unknown`` attribution; and a file directly below the supplier root is
   quarantined as ``region_omitted``.

``auto``
   A file with no directory above it is a legacy omission.  Otherwise the
   region level is read as in ``new``.

Attribution also survives serialisation.  ``FactEntry.partition`` applies the
warehouse convention (an omission belongs to ``GLOBAL`` by default), while
``FactEntry.attribution`` preserves how the supplier actually laid the path out.
An ``unknown`` region is never silently promoted to ``GLOBAL``.

Receipt identity
----------------

:class:`~fsspec.partition.ReceiptBook` maps paths to signed lines.  A line
carries ``receipt``, ``original``, ``revision`` and an optional ``region``.
Expansion merges paths only on an exact ``(receipt, original, revision)`` match,
so:

* three paths with two receipts produce two facts;
* a copy with the same identity in the same receipt adds a physical source to
  the original fact;
* a path absent from the book is unreceipted and stays pending.

``region_declared`` distinguishes a receipt that deliberately has no region from
one whose region scope matters.  Omitting the flag on a line defaults to "declared
when a region value is present".

Quarantine and corrections
--------------------------

Expansion returns ``facts`` and ``quarantine`` separately.  The usual
quarantine reasons are:

``region_mismatch``
   The receipt scope and the directory name disagree.

``identity_mismatch``
   The filename's ``original@revision`` disagrees with the receipt.

``unreceipted``
   The path has no matching receipt line.

``region_omitted`` / ``unknown_attribution``
   A new-layout tree omitted a region that the receipt declared, or the
   directory cannot establish one.

:meth:`~fsspec.partition.PartitionManifest.correct` appends a correction
revision.  It accepts a path, a ``receipt:original@revision`` identity, or an
unambiguous ``original@revision`` identity, and records ``corrected_from``.
The previous revision is untouched, so an archived ``GLOBAL`` fact remains
archived even after a later correction.

Manifest format and replay
--------------------------

A manifest is a JSON document::

   {
     "format": "fsspec-partition-manifest",
     "version": 1,
     "revisions": [
       {
         "revision": 1,
         "operation": "expand",
         "snapshot": "/legacy",
         "created_at": "...",
         "facts": [ ... ],
         "quarantine": [ ... ],
         "receipts": {"source": "receipt-book", "lines": [ ... ]},
         "provenance": {"supplier": "/legacy"}
       }
     ]
   }

Every revision embeds the receipt book used for that revision.  Therefore:

* :meth:`~fsspec.partition.PartitionManifest.read` reconstructs the manifest
  without the original receipt book;
* ``manifest.partition("archived")`` and ``manifest.partition("pending")`` read
  the two warehouse views of any revision;
* ``manifest.replay(revision)`` re-reads an old revision and marks each adopted
  credential ``source="archived"``;
* ``manifest.write_snapshot(path)`` refuses to replace an existing archive, so
  earlier snapshots remain re-readable.

``FactEntry.sources`` lists the actual physical paths, and
``FactEntry.credential`` records which receipt authority (``live`` or
``archived``) was adopted.

See ``examples/partition_manifest.py`` for the complete four-stage scenario.
