.. _reference.columns:

Column associations
===================

:class:`feedparser.columns.Catalog` builds a revision-aware view of the
categories that feedparser reported.  It is a derived helper; it does not
change what :func:`feedparser.parse` returns.

..  code-block:: python

    import feedparser
    from feedparser.columns import build_catalog

    catalog, feeds = build_catalog([
        "supplier-rss.xml",
        "supplier-atom.xml",
    ])

    catalog.associations("story-1")   # every filing for a record
    catalog.recompute()               # records whose default column changed
    catalog.counts()                  # current explicit/default counts
    catalog.counts(1)                 # the first revision's counts

Provenance
----------

Every :class:`~feedparser.columns.Association` preserves the level feedparser
reported and the namespace or scheme it carried:

``level``
    ``feed`` when the category came from ``feed.tags``, ``entry`` when it came
    from ``entry.tags``, and ``source`` when it came from an Atom entry's
    ``source.tags``.

``kind``
    ``explicit`` when the entry (or its source) declared the category itself,
    and ``default`` when the entry inherited the feed's category.

The category key is the ``(scheme, term)`` pair, so two spellings with
different namespaces, such as an RSS ``<category>`` and an
``itunes:category``, remain distinct.

Explicit filings are sticky
---------------------------

A record whose entry carries its own category keeps that filing even when the
feed's default category is later renamed.  Only records that rely on the
default filing appear in :meth:`Catalog.recompute`.  An entry that appears
before the feed's parent category is recorded without a default until a later
revision adds one, at which point only that entry enters the recompute list.

Repeated records
----------------

If the same record id appears more than once and one occurrence declares a
category, both the explicit association and the default association are
retained, each with its own provenance.

History
-------

Each call to :meth:`Catalog.ingest` creates a new revision.  Passing an older
revision number to :meth:`Catalog.associations` or :meth:`Catalog.counts`
replays that revision, so a previously published column can be re-checked.
