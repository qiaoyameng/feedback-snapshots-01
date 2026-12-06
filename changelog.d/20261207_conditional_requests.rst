Changed
-------

*   Restore support for conditional HTTP requests through ``feedparser.parse()``.

    The ``etag`` and ``modified`` parameters are accepted again and are sent
    as the ``If-None-Match`` and ``If-Modified-Since`` request headers.
    Conditional headers are only sent to the URL they were supplied for;
    they are not replayed to a redirect target.

*   Add the ``final_status`` and ``redirect_chain`` result keys.

    These let callers distinguish the status of the original address from
    the status of the final response, and inspect the actual redirect hops,
    while ``status`` continues to report the status of the original
    request.
