"""Domain errors for the trial/formal publication ledger."""

from __future__ import annotations


class TrialLedgerError(Exception):
    """Base class for all ledger domain errors."""


class ValidationError(TrialLedgerError):
    """Raised when an input or command payload is invalid."""


class SignoffRequiredError(TrialLedgerError):
    """Raised when a formal publication is attempted before every area signed."""

    def __init__(self, cycle_id: str, missing: list[str], signed: dict[str, dict]):
        self.cycle_id = cycle_id
        self.missing = list(missing)
        self.signed = signed
        areas = "、".join(self.missing) or "?"
        super().__init__(
            f"formal publication for cycle {cycle_id} blocked: "
            f"missing sign-off for area(s): {areas}"
        )


class SignoffConflictError(TrialLedgerError):
    """Raised when an area already has a different active sign-off."""


class TrialRunStateError(TrialLedgerError):
    """Raised when a trial run is in a state that rejects the requested transition."""
