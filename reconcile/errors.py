"""Domain errors for the order reconciliation scenario.

Every failure mode has its own type so that callers (and tests) can tell a
genuine rejection apart from a successful write that merely looks the same on
screen.
"""

from __future__ import annotations


class ReconciliationError(Exception):
    """Base class for every error raised by the reconcile package."""


class RuleViolationError(ReconciliationError):
    """A cross-item invariant of the full order is violated."""

    def __init__(self, violations: dict[str, list[str]]) -> None:
        self.violations = violations
        super().__init__(f"order rule violations: {violations}")


class VersionConflictError(ReconciliationError):
    """The write-back target moved between decision and publication."""

    def __init__(
        self,
        order_id: str,
        expected_version: int,
        found_version: int,
        *,
        reason: str = "version_moved",
        key: str | None = None,
        expected_item_id: str | None = None,
        found_item_id: str | None = None,
    ) -> None:
        self.order_id = order_id
        self.expected_version = expected_version
        self.found_version = found_version
        self.reason = reason
        self.key = key
        self.expected_item_id = expected_item_id
        self.found_item_id = found_item_id
        super().__init__(
            f"{order_id}: expected version {expected_version}, "
            f"found {found_version} ({reason})"
        )


class AuthorizationError(ReconciliationError):
    """The presented grant is missing, read-only, revoked or out of scope."""


class ContractError(ReconciliationError):
    """A material (board/correction payload) fails its serialization contract."""


class PersistenceError(ReconciliationError):
    """Durable storage or read-back could not be completed."""
