``final_status``
================

The :abbr:`HTTP (Hypertext Transfer Protocol)` status code of the final
response when one or more redirects were followed.

If the feed was not redirected, ``final_status`` will be equal to
``status``.

..  tip::

    ``final_status`` will only be present if the feed was retrieved from a web
    server.  If the feed was parsed from a local file or from a string in memory,
    ``final_status`` will not be present.
