Delivery reconciliation
=======================

``gcsfs.inventory_reconcile`` keeps the intake book for a delivery directory
whose prefix moved from ``old/`` to ``current/``.  It is a small, durable SQLite
ledger so the same rules apply to a filesystem, an operator CLI, and tests.

Rules
-----

- **Absence needs a whole, declared inventory.**  A page is only evidence of
  absence when every page from 1 through the final page is present *and* the
  completed inventory carries a coverage declaration for the prefix.  A cached
  first page with a ``next_page_token`` therefore never retires anything, and
  :meth:`InventoryReconciler.finalize_manifest` raises
  :class:`IncompleteManifestError` for missing pages or a missing declaration.
- **Withdrawal notifications are independent.**  An explicit withdrawal takes
  effect even while listing pages are missing.
- **Migration aliases count once.**  ``declare_identity("old/A1",
  "current/A1")`` makes the new reference the owner; the old reference is
  retired as ``migrated`` and is never counted separately.
- **A completed inventory is a watermark.**  Notifications at or below the
  declared coverage are recorded as covered by that inventory.  A conflicting
  old-directory replay receives a ``covered_by_full_manifest`` receipt naming
  the manifest; a later notification from the new directory applies normally.
- **Cursors commit with effects.**  ``ingest`` advances the source cursor in the
  same transaction as the notification.  A crash after reading but before the
  commit rolls the notification back, so reopening the source redelivers it
  exactly once; replaying an already effective withdrawal does not count it
  twice.

Operator view
-------------

``status()`` returns:

- ``items``: every source reference with its ``canonical_id`` / ``owner``,
  location, active/retired state, reason, and the manifest that retired it.
- ``coverage``: each completed manifest's prefix and ``covers_through`` range.
- ``notifications``: the disposition and receipt of every notification, so the
  covered old replay and the genuinely effective new notification can be told
  apart.

Command line
------------

.. code-block:: console

   $ python -m gcsfs.inventory_reconcile --db ledger.sqlite3 demo
   $ python -m gcsfs.inventory_reconcile --db ledger.sqlite3 status
   $ python -m gcsfs.inventory_reconcile --db ledger.sqlite3 resolve old/A5

The ``demo`` command runs the whole narrative: a cached first page, the A1
migration, A2's separate withdrawal, A3 remaining queryable, A5 retired only by
the completed full inventory, the covered old replay of notification 41, and
the effective new notification 42 adding A4.
