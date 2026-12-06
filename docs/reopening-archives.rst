.. _advanced.reopen:

Reopening an Archived Feed
==========================

A parsed result can be archived and later reopened against a new response
base.  This is useful when the address that serves a feed changes (for
example, after moving to a new CDN) but the previously parsed archive should
keep its content.

Archives keep three things for each content value:

* the original, relative literal (for example ``bild.png``);
* the effective base URI that references were resolved against;
* which declaration supplied that base: the response, an
element's ``xml:base``, or the parent chain.

Content details also record their language and its declaration, and external
``content`` items record both the relative ``src`` and the resolved address.
Standalone link elements record whether their address depended on the
response.

..  code-block:: pycon

    >>> import feedparser
    >>> d = feedparser.parse("$READTHEDOCS_CANONICAL_URL/examples/atom10.xml")
    >>> d.entries[0].content[0].base_source
    'attribute'

Reopening with a new response base
----------------------------------

..  pycon:: python

    >>> reopened = feedparser.reopen(
    ...     d,
    ...     response_url="https://cdn.example/feeds/",
    ...     response_headers={"content-location": "atom10.xml"},
    ... )
    >>> reopened.base
    'https://cdn.example/feeds/atom10.xml'

Only references that were resolved against the response origin are rewritten.
Values that declared an absolute ``xml:base`` (and references that were
already absolute) keep their addresses.  Reopening does not modify the
original archive, so the same archive can be reopened repeatedly:

..  code-block:: pycon

    >>> feedparser.reopen(d, response_headers={"content-location": "feed.atom"})
    >>> feedparser.reopen(d, response_url="https://cdn.example/feeds/")

Resolving a recorded response
-----------------------------

When a response is recorded rather than requested, pass its address as
``response_url`` so a relative ``Content-Location`` can be resolved against
it.  The same original bytes can also be passed directly:

..  code-block:: pycon

    >>> d = feedparser.parse(
    ...     response_bytes,
    ...     response_headers={"content-location": "news/feed.atom"},
    ...     response_url="https://origin.example/feed.atom",
    ... )

Without a usable response base, content values keep their pending state:
the original literal is readable, ``base_pending`` is true, and references
are not guessed.

Disabling resolution
--------------------

Passing ``resolve_relative_uris=False`` to :func:`feedparser.parse` keeps the
original literals in embedded markup and in external ``src`` values.  Reopen
preserves that choice, so the literals remain readable.
