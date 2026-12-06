Changed
-------

*   Cache the ``rel="enclosure"`` link scan used by the
    ``entries[i].enclosures`` compatibility entry point.  Repeated reads
    (such as pricing checks, selecting the full feature, and retrying a
    download) no longer re-walk every ``links`` entry, so long episode pages
    with many ordinary ``alternate`` and comment links scan those unrelated
    links only when the links state changes.

    The cache invalidates automatically when links are appended to, the whole
    ``links`` list is replaced (including with an empty list), or a link's
    ``rel`` is edited in place -- including a mutable link shared by two
    entries, whose relation change is then visible to both entries.  Every
    read still returns fresh, independent ``FeedParserDict`` objects in the
    actual ``rel="enclosure"`` link order with the existing fields (the
    ``rel`` key is omitted); annotating a returned enclosure never writes
    back to the source links or pollutes a later read.
