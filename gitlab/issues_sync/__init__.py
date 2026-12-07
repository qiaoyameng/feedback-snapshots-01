"""Resumable incremental issue collection for GitLab projects."""

from __future__ import annotations

from collections.abc import Sequence

import gitlab
from gitlab.issues_sync.collector import (
    CollectionResult,
    FetchedPage,
    IssueCollector,
    PageResult,
)
from gitlab.issues_sync.store import (
    IssueRecord,
    IssueState,
    Observation,
    ObservationStatus,
    PageCommitResult,
    PageRecord,
    RunRecord,
    SourceWindow,
    StateStore,
)

__all__ = [
    "CollectionResult",
    "FetchedPage",
    "IssueCollector",
    "IssueRecord",
    "IssueState",
    "Observation",
    "ObservationStatus",
    "PageCommitResult",
    "PageRecord",
    "PageResult",
    "RunRecord",
    "SourceWindow",
    "StateStore",
    "collect_projects",
]


def collect_projects(
    gl: gitlab.Gitlab,
    projects: Sequence[str | int],
    *,
    store: StateStore,
    window: SourceWindow | None = None,
    per_page: int = 100,
) -> CollectionResult:
    """Start and finish one incremental run over ``projects``."""

    collector = IssueCollector(gl, store, per_page=per_page)
    run = collector.begin_run(projects, window)
    return collector.collect(run.run_id)
