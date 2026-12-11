"""Domain errors for the versioned batch archive / QC / publish workflow."""

from __future__ import annotations


class BatchWorkflowError(Exception):
    """Base class for all workflow rule violations."""


class VersionAuthorizationError(BatchWorkflowError):
    """A QC result cannot authorize publication of a different detail version.

    Raised when the QC record bound to a result points at a detail set whose
    fingerprint differs from the version requested for publication (the exact
    "stale v1 pass must not switch A to v2" situation).
    """


class QcNotPassedError(BatchWorkflowError):
    """Publication was attempted without a matching, passing QC result."""


class NotFoundError(BatchWorkflowError):
    """A referenced batch / version / QC record does not exist."""


class DuplicateVersionError(BatchWorkflowError):
    """A receipt or version would collide with an existing record."""
