########################################
Incremental issue collection (resumable)
########################################

``gitlab.issues_sync`` collects project issues by the ``updated_at`` window
used by the GitLab issues API. It sends every page request through
``python-gitlab`` and persists enough state to resume after an interruption
between a database commit and page confirmation.

Basic usage
===========

.. code-block:: python

   import gitlab
   from gitlab.issues_sync import IssueCollector, SourceWindow, StateStore

   gl = gitlab.Gitlab(url, token)

   with StateStore("issues.sqlite3") as store:
       collector = IssueCollector(gl, store, per_page=100)
       run = collector.begin_run(
           ["group/project-a", "group/project-b"],
           SourceWindow(updated_after="2026-11-01T00:00:00Z"),
       )
       result = collector.collect(run.run_id)

       for issue in result.pending:
           print("needs review:", issue.project_id, issue.iid)

To resolve pending issues through single-issue lookups:

.. code-block:: python

   still_pending = collector.reconcile_pending(run.run_id)

Resuming
========

If the process stops after a page has been committed but before it has been
confirmed, call ``resume()``. The page is re-read from GitLab, new rows are
deduplicated, and the page is confirmed exactly once before collection moves on:

.. code-block:: python

   with StateStore("issues.sqlite3") as store:
       collector = IssueCollector(gl, store)
       result = collector.resume()

The saved source window is kept in the database. A new run started without an
explicit window reuses that window, so the next increment reads the same
``updated_after``/``updated_before`` range as the previous run.

State model
===========

* Observations are keyed by ``(project, IID, updated timestamp, state)``.
  Replaying a page therefore never creates a duplicate, and the original page
  and row position are preserved.
* Within a project, the newest ``updated_at`` wins. Projects are independent:
  the same IID in two projects produces separate states.
* When two observations share the latest timestamp but carry different states,
  both are retained as selected and marked pending. Nothing is silently
  overwritten.
* A single-issue lookup confirms exactly one state. It can replace a confirmed
  state only if the lookup itself reports a later timestamp; a replay at the
  same or an older timestamp cannot roll the result back.

Page lifecycle
==============

Each page moves through two separate database transactions:

1. **Committed**: observations and the page record (including its continuation
   URL and next page number) are stored together.
2. **Confirmed**: the page is marked confirmed and the project's confirmed
   page counter advances.

A page that is committed but not confirmed is the only thing ``resume()``
needs to find; it does not rely on in-memory cursors.
