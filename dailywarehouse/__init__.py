# mypy: allow-untyped-defs, allow-incomplete-defs, allow-untyped-calls
# mypy: no-warn-return-any, allow-any-generics

"""Daily warehouse batch acceptance and publication.

The package implements a single-writer release pipeline on top of Alembic
managed schema revisions:

* :mod:`.store` holds the control-plane tables, the read-only reader,
  acceptance/publication transactions and the signed query record.
* :mod:`.sources` defines signed volume manifests and the two signed
  source bundles.
* :mod:`.platform_volumes` materializes the second source family, including
  its overlapping correction parts and its revision ledger.
* :mod:`.ingest` compiles signed source ranges into immutable warehouse
  volumes and records per-part contribution digests.
* :mod:`.service` wires the pieces together for staging, late delivery,
  replacement, acceptance and publication.
* :mod:`.scenario` runs the full production drill end to end.
"""

__all__ = [
    "BatchStore",
    "Reader",
    "StoreError",
    "SourceSet",
    "WarehouseService",
    "run_scenario",
]


def __getattr__(name: str):
    if name in ("BatchStore", "Reader", "StoreError"):
        from . import store

        return getattr(store, name)
    if name == "SourceSet":
        from .sources import SourceSet

        return SourceSet
    if name == "WarehouseService":
        from .service import WarehouseService

        return WarehouseService
    if name == "run_scenario":
        from .scenario import run_scenario

        return run_scenario
    raise AttributeError(name)
