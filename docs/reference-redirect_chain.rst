``redirect_chain``
==================

A list describing each :abbr:`HTTP (Hypertext Transfer Protocol)` response
received while following redirects.  Each item is a dictionary with the
following keys:

``status``
    The status code of the response.
``url``
    The :abbr:`URL (Uniform Resource Locator)` that returned this response.
``headers``
    The response headers, with lowercase names.

The first item describes the response to the original requested address
and the last item describes the response that provided the feed.

..  tip::

    ``redirect_chain`` will only be present if the feed was retrieved from a web
    server and one or more redirects were followed.  It will not be present if
    the feed was parsed from a local file or from a string in memory.
