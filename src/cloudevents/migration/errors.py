class MigrationError(Exception):
    """Base class for all migration-ledger errors."""


class EventNotFoundError(MigrationError):
    """Raised when an operation references an identity unknown to the ledger."""


class EntryWithdrawnError(MigrationError):
    """Raised when a message targets an entry version that has been withdrawn."""

    def __init__(self, specversion: str, mode: str) -> None:
        self.specversion = specversion
        self.mode = mode
        super().__init__(
            f"Entry mode '{mode}' no longer accepts CloudEvents specversion "
            f"{specversion!r}; the new-version entry has been withdrawn"
        )


class SupplementVerificationError(MigrationError):
    """Raised when a time supplement fails issuer or signature verification."""


class WireDecodeError(MigrationError):
    """Raised when a wire message cannot be decoded into a CloudEvent."""


class InjectedCrash(BaseException):
    """
    Simulates process death at a crash point.

    It intentionally derives from ``BaseException`` so that broad
    ``except Exception`` handlers in ingestion code cannot swallow the
    simulated crash.  The crash drill worker additionally supports a real
    ``os._exit`` action for true process-kill validation.
    """

    def __init__(self, point: str, context: dict | None = None) -> None:
        self.point = point
        self.context = context or {}
        super().__init__(f"Injected crash at '{point}'")
