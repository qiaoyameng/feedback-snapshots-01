"""Domain errors for the device measurement batch ledger."""

from __future__ import annotations


class MeasureBatchError(Exception):
    """Base class for every error raised by the measurement batch system."""


class UnknownUnitError(MeasureBatchError):
    """Raised when a conversion is requested for a unit with no active rule."""


class UnknownDefinitionError(MeasureBatchError):
    """Raised when a provenance references a device definition that is not registered."""


class InvalidSignatureError(MeasureBatchError):
    """Raised when a device signature cannot be verified."""


class SourceRequiredError(MeasureBatchError):
    """Raised when a record without verified source tries to enter the current version."""


class InvalidTransitionError(MeasureBatchError):
    """Raised when an entry cannot move between workflow states."""


class RegistryChangeError(MeasureBatchError):
    """Raised for invalid conversion registry change lifecycle operations."""


class ArchiveFormatError(MeasureBatchError):
    """Raised when an archived CSV does not match the three-column contract."""
