"""Versioned regional survey coverage and weighted quantile reporting.

Public entry points:

* :class:`SurveyService` — ingestion, immutable release issuance, pinned
  reads, pagination and CSV export.
* :class:`SurveyStore` — SQLite persistence and frozen release snapshots.
* :func:`weighted_nearest_rank` — the nearest-rank weighted quantile rule.
* :func:`resolve_batch` / :func:`build_release_computation` — the pure
  reconciliation and aggregation engine.
* :func:`build_demo_service` — the canonical scenario with v1/v2/v3 releases.
"""

from __future__ import annotations

from .demo import PERIOD_ID, REGION_LABELS, build_demo_service
from .engine import (
    Ballot,
    FrameRow,
    PersonResolution,
    build_region_report,
    build_release_computation,
    resolve_batch,
    resolve_person,
)
from .quantile import (
    LEGAL_VALUE_MAX,
    LEGAL_VALUE_MIN,
    P50,
    P95,
    is_legal_value,
    weighted_nearest_rank,
)
from .service import SurveyNotFound, SurveyService
from .store import SurveyStore, SurveyStoreError

__all__ = [
    "Ballot",
    "FrameRow",
    "LEGAL_VALUE_MAX",
    "LEGAL_VALUE_MIN",
    "P50",
    "P95",
    "PERIOD_ID",
    "PersonResolution",
    "REGION_LABELS",
    "SurveyNotFound",
    "SurveyService",
    "SurveyStore",
    "SurveyStoreError",
    "build_demo_service",
    "build_region_report",
    "build_release_computation",
    "is_legal_value",
    "resolve_batch",
    "resolve_person",
    "weighted_nearest_rank",
]

__version__ = "1.0.0"
