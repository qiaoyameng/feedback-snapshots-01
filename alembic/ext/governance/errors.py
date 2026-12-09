"""Governance errors.

All errors raised by the governance extension derive from
:class:`GovernanceError` so that calling code can distinguish governance
failures (scope, version or evidence problems) from ordinary Alembic
:class:`~alembic.util.CommandError` failures.
"""

from __future__ import annotations


class GovernanceError(Exception):
    """Base class for errors raised by the governance extension."""


class UnknownGrantError(GovernanceError):
    """Raised when a grant id or version is not in the registry."""


class InvalidAuthorizationError(GovernanceError):
    """Raised when an authorization grant is malformed or non-monotonic."""


class MixedScopeError(GovernanceError):
    """Raised when one migration stream mixes two authorization scopes."""


class ReportReplayError(GovernanceError):
    """Raised when a stored report cannot be replayed verbatim."""
