.. change::
    :tags: feature, batch, sqlite

    Added :mod:`alembic.testing.batch_provenance`, a regression-audit
    toolkit for SQLite "move and copy" batch recreates.  It records the
    insert plan and a snapshot of the selected primary keys, journals
    explicit updates between recreates (including updates that store the
    same literal as a default), and reports each final cell's origin, the
    renamed source column's identity, and the rebuild at which the new basis
    took effect.  Offline SQL, a reopened database file, and an unfinished
    migration are reported separately, with only the claims each artifact
    can support; audits read the requested keys rather than rescanning the
    product.
