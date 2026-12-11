"""Versioned batch archive / QC / publication workflow using aiosqlite.

Public entry points:

* :class:`BatchWorkflowStore` — durable versioned records and workflow rules.
* :func:`open_store` — async context manager for a store backed by one SQLite
  file through aiosqlite.
* :func:`run_timeline` — the canonical A-v1/A-v2/B scenario from the task.
* :func:`verify_after_restart` — reopen the database and read results twice.

Command line::

    python -m batch_workflow demo --db /tmp/batch.db
    python -m batch_workflow verify --db /tmp/batch.db
"""

from .errors import (
    BatchWorkflowError,
    DuplicateVersionError,
    NotFoundError,
    QcNotPassedError,
    VersionAuthorizationError,
)
from .scenario import (
    REPORT_DATE,
    run_timeline,
    run_demo,
    verify_after_restart,
)
from .store import (
    BatchWorkflowStore,
    DetailLineInput,
    compute_fingerprint,
    open_store,
    report_text,
)

__all__ = [
    "BatchWorkflowError",
    "BatchWorkflowStore",
    "DetailLineInput",
    "DuplicateVersionError",
    "NotFoundError",
    "QcNotPassedError",
    "REPORT_DATE",
    "VersionAuthorizationError",
    "compute_fingerprint",
    "open_store",
    "report_text",
    "run_demo",
    "run_timeline",
    "verify_after_restart",
]
