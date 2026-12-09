"""Measurement handoff precision/type-loss regression package.

Public entry points:

* :func:`measurement_handoff.audit.run_audit` — streaming dual-path audit of a
  BSON volume corpus, writing ledger/collisions/summary artifacts.
* :func:`measurement_handoff.acceptance.run_checks` — requirement battery
  (curated incidents + 100k shard/order invariance + 64 MiB budget).
* :func:`measurement_handoff.corpus.curated_specs` /
  :func:`measurement_handoff.corpus.generate_specs` — deterministic fixtures.

The package only depends on the repository's own ``bson`` implementation and
the Python standard library.
"""

from __future__ import annotations

__version__ = "1.0.0"

from .acceptance import run_checks
from .audit import compare_runs, run_audit
from .corpus import curated_specs, generate_specs, write_corpus_dir
from .model import Decision, LossKind, OriginalKind, PathId

__all__ = [
    "Decision",
    "LossKind",
    "OriginalKind",
    "PathId",
    "__version__",
    "compare_runs",
    "curated_specs",
    "generate_specs",
    "run_audit",
    "run_checks",
    "write_corpus_dir",
]
