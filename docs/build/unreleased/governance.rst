.. change::
    :tags: feature, autogenerate

    Added the :mod:`alembic.ext.governance` extension for scoped,
    version-pinned governance of autogenerate.  A review is bound to one
    immutable, versioned authorization grant and runs only inside the
    namespaces that grant covers, so a same-named table owned by another
    team is no longer offered for removal while the local team's table is
    skipped.  Every candidate in the resulting
    :class:`~alembic.ext.governance.GovernanceReport` records its owner,
    the exact grant version (with content digest), the real reflected
    table structure and its scope; reports are checksummed and replayable,
    and :class:`~alembic.ext.governance.MigrationGuard` enforces one
    approved scope per migration stream.  Scoped reflection reuses one
    cached inspector, so changing one authorization in a multi-namespace
    database costs well under a quarter of a full-database review.
