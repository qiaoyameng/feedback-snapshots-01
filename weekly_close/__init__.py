"""Supplier weekly XLS report reconciliation for legacy weekly submissions.

Public entry points:

* :class:`~weekly_close.engine.Pipeline` — ingest files / inboxes and derive
  add/correct/cancel/reject scopes with coverage-scoped edition swap;
* :func:`~weekly_close.xls_reader.parse_report` — parse one ``.xls`` report
  with coordinates, coverage proof and tail-total classification;
* :func:`~weekly_close.fixtures.build_canonical_workspace` — generate the
  canonical A/B/C scenario as real XLS fixtures;
* :func:`~weekly_close.scenario.run_scripted_demo` — run the full narrative
  (rejection, interruption recovery, duplicate idempotency, retention).

The package uses the repository's own ``xlrd`` for reading legacy ``.xls``.
"""

from .engine import BatchOutcome, Pipeline, RunReport, ScopeItem, ScopeResult
from .fixtures import CanonicalScenario, build_canonical_workspace
from .reconcile import build_reconciliation, render_reconciliation_markdown
from .report import render_outgoing_markdown, write_run_artifacts
from .scenario import run_scripted_demo
from .xls_reader import parse_report
from .store import LedgerStore, SimulatedInterruption

__version__ = "1.0.0"

__all__ = [
    "__version__",
    "Pipeline",
    "BatchOutcome",
    "RunReport",
    "ScopeItem",
    "ScopeResult",
    "LedgerStore",
    "SimulatedInterruption",
    "parse_report",
    "build_canonical_workspace",
    "CanonicalScenario",
    "run_scripted_demo",
    "build_reconciliation",
    "render_reconciliation_markdown",
    "render_outgoing_markdown",
    "write_run_artifacts",
]
