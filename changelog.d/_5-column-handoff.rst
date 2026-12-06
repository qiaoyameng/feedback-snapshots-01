Added
-----

*   Add ``feedparser.ColumnHandoff``, a local handoff for supplier
    columns split into front and continuation pages.  Pages are assigned by
    declared column, issue, and page metadata plus the actual ``self`` and
    ``next`` links, revisions are ordered by supplier revision rather than
    arrival time, and incomplete or conflicted chains are reported while the
    last published edition remains readable.
