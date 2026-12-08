"""Exception types for the signed ledger package."""


class LedgerError(Exception):
    """Base class for every ledger integrity failure."""


class FrameError(LedgerError):
    """A frame is truncated, malformed or fails its content digest."""


class SignatureError(LedgerError):
    """A signed boundary does not verify against the trusted key."""


class ManifestError(LedgerError):
    """The manifest contradicts the bytes it claims to describe."""


class PublicationError(LedgerError):
    """A publication is incomplete, unknown or not fully signed."""


class JournalError(LedgerError):
    """The append-only event journal is inconsistent or tampered with."""
