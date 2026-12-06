.. _advanced.column_handoff:

Column Handoff
==============

Some suppliers split a column into a front page and one or more continuation
pages.  Continuation pages frequently omit the column title, so the title,
entry links, and entry titles cannot be used to decide that a page belongs to a
column: the same title or link may be published by another column.

``feedparser.ColumnHandoff`` assigns pages to a column edition using only
the supplier's declared column id, issue, and page number, together with the
relationship declared by the feed's actual ``self`` and ``next`` links.  It is
a local handoff: it does not fetch pages and does not follow any link.

Declaring a page
----------------

Suppliers declare page metadata in a namespace whose URI contains
``"handoff"`` (for example ``https://example.org/ns/column-handoff``).  The
metadata may be one aggregate element::

    <fh:handoff column="world" issue="2026-49" page="1"
                revision="1" signed="desk-a"/>

or separate elements::

    <fh:column>world</fh:column>
    <fh:issue>2026-49</fh:issue>
    <fh:page>1</fh:page>
    <fh:revision>1</fh:revision>
    <fh:signed>desk-a</fh:signed>

A page also carries the normal ``self`` and ``next`` links::

    <link rel="self" href="https://example.test/world/2026-49/1"/>
    <link rel="next" href="https://example.test/world/2026-49/2"/>

``page`` is a one-based page number.  ``revision`` is the supplier's revision
number for that page and defaults to 1.  ``signed`` identifies the desk that
signed the page; an unsigned page is never placed in a published edition.
``replaces`` may name the page that a revision replaces.  ``withdraw`` removes
an entry by id from the page it corrects::

    <fh:replaces>1</fh:replaces>
    <fh:withdraw ref="e-b"/>

Entry metadata
~~~~~~~~~~~~~~

An entry's supplier is read from the entry's ``source`` element, including its
``id``, title, and link.  A revision can replace an entry by publishing the
same entry id with a different ``source``.

Reading an edition
------------------

..  code-block:: python

    import feedparser

    handoff = feedparser.ColumnHandoff()
    handoff.ingest(feedparser.parse(front_page))
    handoff.ingest(feedparser.parse(continuation_page))

    edition = handoff.read("world", "2026-49")
    edition.title
    edition.entries
    edition.sources

``ingest()`` accepts either a parsed result or feed text.  Passing
``advance=False`` records an arrival without changing the publication history.

``read(column, issue)`` returns the published edition.  ``read(column, issue,
sequence=...)`` returns the edition as it stood after the given publication.
``history(column, issue)`` lists every published state, and
``read_page(column, issue, page, revision=...)`` reads a page at an old
revision.

Revisions
---------

Pages are ordered by the supplier's revision number, not by arrival time.  A
revision is an overlay on the revision it replaces: entries it names replace
entries with the same id, ids it withdraws are removed, and entries it does not
mention remain.  A titleless correction of page 1 therefore keeps the title of
the signed page 1, while still being able to withdraw one of its entries.

A revision that arrives after a higher revision has already been registered is
retained for ``read_page()`` but never becomes part of the current edition.

Edition rules
-------------

*   The edition title comes only from the signed front page (page 1).
*   Pages are joined into one edition only when their declared issue and page
    numbers are the same and consecutive from page 1.
*   Consecutive pages must agree: the earlier page's ``next`` link must point
    at the later page's ``self`` link.
*   A missing page, a broken chain, or two signed declarations at the same
    position with the same revision but different content is reported in
    ``edition.diagnostics``.
*   When the incoming chain is incomplete or conflicted, ``read()`` returns the
    most recently published edition and attaches the current missing-page or
    conflict diagnostics.  If nothing has ever been published,
    ``edition.published`` is false.

A continuation page from another issue, or from another column with the same
title or entry links, never contributes to the current edition.
