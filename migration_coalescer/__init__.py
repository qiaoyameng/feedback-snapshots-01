"""Observable migration-history coalescing for Alembic/SQLite batch rebuilds.

This package implements the contract-aware shortening of generator-emitted
Alembic SQLite migrations that contain consecutive table-copy (batch rebuild)
steps.  It provides:

* declarative migration scenarios (the "migration generator" output class),
* a SQLite readback + independent-connection write-probe observer,
* a safety-gated coalescing planner that only merges consecutive rebuilds
  when the intermediate state is observationally inert,
* a differential verification harness comparing two (or three) migration
  histories at every transition, including downgrade and failure rollback,
* a million-row disk-write economy benchmark,
* restart/retry and crash-recovery checks.

The package only uses the public Alembic operations API and real Alembic
script runs; it never patches Alembic internals.
"""

from .contracts import Expectation
from .contracts import ProbeSpec
from .contracts import QuerySpec
from .contracts import Scenario
from .contracts import Step
from .observe import Snapshot
from .observe import capture_snapshot
from .observe import compare_snapshots
from .coalesce import BoundaryDecision
from .coalesce import decide_boundary
from .verify import VerificationReport
from .verify import run_verification

__all__ = [
    "Expectation",
    "ProbeSpec",
    "QuerySpec",
    "Scenario",
    "Step",
    "Snapshot",
    "capture_snapshot",
    "compare_snapshots",
    "BoundaryDecision",
    "decide_boundary",
    "VerificationReport",
    "run_verification",
]

__version__ = "1.0.0"
