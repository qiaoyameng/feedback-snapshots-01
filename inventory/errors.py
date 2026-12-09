"""Typed errors for the inventory read model.

The key distinction demanded by the scenario is between *missing evidence*
(a consistent same-version view could not be obtained or verified) and a
*real result* (including a genuinely empty shop).  :class:`SnapshotVersionUnavailable`
is raised by a read port when a version cannot be read; the service converts
it into a tagged ``EVIDENCE_UNAVAILABLE`` snapshot for the together-read
flow and into :class:`ConsistencyEvidenceUnavailable` for explicit
historical reopen.
"""

from __future__ import annotations

from typing import Any

from inventory.contract import EvidenceGap, EvidenceReason

#: MongoDB server error code for a snapshot whose history has expired.
SNAPSHOT_TOO_OLD_CODE = 246


class InventoryError(Exception):
    """Base class for all inventory read-model errors."""


class SnapshotVersionUnavailable(InventoryError):
    """A read port could not establish or pin a snapshot version.

    :param reason: machine-readable reason from :class:`EvidenceReason`.
    :param message: human-readable explanation.
    :param code: optional driver/server error code.
    :param operation: the operation that failed (``count`` / ``find`` / ...).
    """

    def __init__(
        self,
        reason: EvidenceReason,
        message: str,
        *,
        code: int | str | None = None,
        operation: str = "",
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.message_text = message
        self.code = code
        self.operation = operation
        if cause is not None:
            self.__cause__ = cause

    def as_gap(self) -> EvidenceGap:
        return EvidenceGap(
            reason=self.reason,
            message=self.message_text,
            operation=self.operation,
            code=self.code,
        )


class ConsistencyEvidenceUnavailable(InventoryError):
    """Raised by strict/reopen APIs when no provable consistent view exists."""

    def __init__(self, gap: EvidenceGap) -> None:
        super().__init__(f"consistency evidence unavailable: {gap.reason.value}: {gap.message}")
        self.gap = gap


def error_code(exc: BaseException) -> int | str | None:
    """Best-effort extraction of a server error code from a driver error."""
    code: Any = getattr(exc, "code", None)
    if isinstance(code, (int, str)):
        return code
    details = getattr(exc, "details", None)
    if isinstance(details, dict):
        raw = details.get("code")
        if isinstance(raw, (int, str)):
            return raw
    return None


def is_snapshot_history_error(exc: BaseException) -> bool:
    """Return whether ``exc`` is a stale/expired snapshot history failure."""
    if error_code(exc) == SNAPSHOT_TOO_OLD_CODE:
        return True
    normalized = str(exc).replace(" ", "").lower()
    return "snapshottooold" in normalized or "snapshothistory" in normalized


def classify_driver_error(exc: BaseException, *, operation: str = "") -> EvidenceGap:
    """Map a PyMongo/driver failure to a structured :class:`EvidenceGap`.

    Snapshot-history failures (for example MongoDB's ``SnapshotTooOld``,
    code 246) mean an issued version can no longer be reopened; snapshot
    feature errors mean the deployment cannot provide a same-version view.
    Other failures that prevent the reads are classified as transport or
    unknown evidence gaps.
    """
    code = error_code(exc)
    text = str(exc).lower()
    normalized_text = text.replace(" ", "")
    type_name = type(exc).__name__

    if code == SNAPSHOT_TOO_OLD_CODE or "snapshottooold" in normalized_text:
        reason = EvidenceReason.SNAPSHOT_EXPIRED
    elif "snapshot" in text and (
        "require mongodb 5.0" in text
        or "snapshot reads require" in text
        or ("not supported" in text and "snapshot" in text)
    ):
        reason = EvidenceReason.SNAPSHOT_UNSUPPORTED
    elif "snapshot" in text:
        reason = EvidenceReason.SNAPSHOT_EXPIRED
    elif type_name in {
        "ConnectionFailure",
        "ServerSelectionTimeoutError",
        "NetworkTimeout",
        "AutoReconnect",
        "SocketError",
    }:
        reason = EvidenceReason.TRANSPORT
    elif type_name == "ConfigurationError" and "snapshot" in text:
        reason = EvidenceReason.SNAPSHOT_UNSUPPORTED
    else:
        reason = EvidenceReason.UNKNOWN

    return EvidenceGap(
        reason=reason,
        message=f"{type_name}: {exc}",
        operation=operation,
        code=code,
    )


def snapshot_gap_from_any(exc: BaseException, *, operation: str = "") -> EvidenceGap:
    """Normalize any failure from a read-port call into an evidence gap."""
    if isinstance(exc, SnapshotVersionUnavailable):
        gap = exc.as_gap()
        if operation and not gap.operation:
            gap.operation = operation
        return gap
    return classify_driver_error(exc, operation=operation)
