"""Daily reference-observation report built on top of python-gitlab.

The package keeps two facts strictly separate:

* **project commits** — de-duplicated by ``(project, full SHA)`` with
  provenance pointing at the exact reference/page observation that found
  each commit;
* **reference observations** — one row per ``(project, kind, full name)``
  per round, recording the resolved starting head/page, the last head
  individually verified (the round's *ending head*), the observation order
  and the scan status (complete / partial / confirmed deleted /
  unobserved).

The local HTTP sample server in :mod:`daily_report.sample_server` reproduces
the force-push / transient-failure / persistent-loss / redelivery /
deletion-404 scenarios used by ``scripts/verify_daily_report.py`` and the
pytest suite under ``tests/daily_report``.
"""

from __future__ import annotations

from .collector import Collector, SimulatedCrash
from .identity import BRANCH, TAG, RefKey, parse_ref_spec
from .report import build_report, write_outputs
from .store import ReportStore
from .gitlab_source import GitLabSource, ProjectHandle, RefHead

__all__ = [
    "BRANCH",
    "TAG",
    "Collector",
    "GitLabSource",
    "ProjectHandle",
    "RefHead",
    "RefKey",
    "ReportStore",
    "SimulatedCrash",
    "build_report",
    "parse_ref_spec",
    "write_outputs",
]

__version__ = "1.0.0"
