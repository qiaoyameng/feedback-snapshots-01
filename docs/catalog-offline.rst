Offline catalog collection
==========================

:mod:`parsel.catalog` adds a durable, offline-reviewable collection layer on
top of :class:`~parsel.Selector`. It targets supplier catalogs whose index is
XML while successor pages may be HTML or XML.

Design rules
------------

* Two catalogs may reference the same page. The request is made once and the
  bytes are stored once; every catalog keeps its own interpretation using its
  columns, pagination parameter, issue and successor rule, and records the
  source page on every product and edge.
* A page with no products can still carry a valid successor. A branch ends
  only on a page without a successor, an explicit missing face, a cycle, or a
  successor confirmed dead after retries.
* A list is published as complete only when *every* branch declared by the
  catalog issue has termination evidence. Other catalogs that are complete
  are still published, and the blocking catalog reports concrete gaps.
* All writes are idempotent. Replaying an interrupted run never duplicates a
  product row or a successor edge.

Archive layout
--------------

Given a store root, :class:`~parsel.catalog.CatalogStore` maintains::

    <root>/
      state/catalog.db        # tickets, issues, branches, visits, records, edges
      journal/events.jsonl    # append-only event trail
      raw/<hh>/<sha256>.bin   # one file per distinct response body
      published/<catalog>/<issue>/manifest.json

Requests are identified by a canonical ``GET <url>?<sorted-query>`` key.
Saving different bytes under the same key raises
:class:`~parsel.catalog.ResponseConflict`.

Issue pinning and late retries
------------------------------

Each :class:`~parsel.catalog.RequestTicket` records the catalog, issue and
branch it was issued for. When a catalog switches issue:

* the old issue is marked superseded;
* a retry still in flight stays bound to the old issue, so a late response can
  only supplement old-issue records;
* :meth:`~parsel.catalog.Collector.reuse_plan` compares the new index against
  stored requests. A branch is reusable only when URL and pagination
  parameters match a stored response exactly. Changed parameters or added
  branches are listed for refetch with the reason.

Interruption recovery
---------------------

A response is saved before its interpretation is recorded. If the process
stops in between, :meth:`~parsel.catalog.Collector.resume` finds visits
without a matching edge (``pending_interpretations``), replays the stored
bytes through the catalog rules, and then continues walking. Already visited
pages are followed through their stored edges, so progress is neither lost
nor re-fetched and no catalog gets a second copy of another catalog's line.

Gaps
----

:class:`~parsel.catalog.BranchStatus` distinguishes ``terminated`` from
blocking states. :meth:`~parsel.catalog.CatalogStore.gaps` returns one
:class:`~parsel.catalog.Gap` per blocking branch with its kind
(``cycle``, ``dead_successor``, ``missing_face`` or ``unfinished``), URL and
detail, including the visited chain for cycles. Publishing an issue with gaps
raises :class:`~parsel.catalog.IncompleteListError` carrying the same list.

Local acceptance entry points
-----------------------------

The three entry points work fully offline against the archive:

* :func:`~parsel.catalog.accept_response` (CLI ``accept-response``) receives a
  response body for an open ticket and rejects unknown or closed tickets.
* :func:`~parsel.catalog.accept_manifest` (CLI ``publish``) publishes a
  completed list and re-derives its digest from disk.
* :func:`~parsel.catalog.verify_provenance` (CLI ``provenance``) traces one
  product record back to its stored original page, re-applies the recorded
  extraction rule and confirms the byte hash.

``verify-archive`` re-hashes every stored body and checks every record, edge
and visit reference plus the published manifests.

CLI::

    parsel-catalog --store ./archive run --specs mypkg.specs:SPECS \\
        --catalog A --issue 2026-11 --index-url https://example.test/indexA
    parsel-catalog --store ./archive resume --specs mypkg.specs:SPECS \\
        --catalog A --issue 2026-11
    parsel-catalog --store ./archive gaps --catalog A --issue 2026-11
    parsel-catalog --store ./archive publish --catalog A --issue 2026-11
    parsel-catalog --store ./archive verify-archive
