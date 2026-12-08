"""Exception types for the material-vocabulary engine."""

from __future__ import annotations


class VocabError(Exception):
    """Base class for all vocabulary engine errors."""


class VocabVersionNotFound(VocabError, KeyError):
    """Raised when a batch references a vocabulary version that was never published."""

    def __init__(self, version_id: str) -> None:
        self.version_id = version_id
        super().__init__(f"unknown vocabulary version: {version_id!r}")


class VocabBatchClosed(VocabError):
    """Raised when a closed/cancelled batch is asked to process more records."""


class VocabDataError(VocabError):
    """Raised when vocabulary input data is malformed."""
