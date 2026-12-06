Added
-----

*   Add ``FeedParserDict.get_explicit()`` to distinguish a vendor-declared
    ``updated`` date from the deprecated ``published`` fallback while keeping
    ``get()`` compatible for existing consumers.

*   Parse JSON Feed ``date_modified`` into ``updated``.

*   Add ``feedparser.archive`` for migrating subscription catalogs to
    coverage-based incremental watermarks.  Legacy catalog rows, revisions,
    version evidence, credentialed scan receipts, gap-aware watermarks,
    restart state, and immutable read-only views are preserved locally.
