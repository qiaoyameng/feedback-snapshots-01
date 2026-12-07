"""Exception types for the supplier batch import pipeline."""


class SupplierBatchError(Exception):
    """Base class for all supplier batch import errors."""


class BundleFormatError(SupplierBatchError):
    """The import file is missing required envelope fields or is not valid JSON."""


class DigestMismatchError(SupplierBatchError):
    """A delivered block's content digest does not match the manifest digest."""

    def __init__(
        self, file_id: str, version: str, block_id: str, expected: str, actual: str
    ):
        self.file_id = file_id
        self.version = version
        self.block_id = block_id
        self.expected = expected
        self.actual = actual
        super().__init__(
            f"digest mismatch for {file_id}/{version}/{block_id}: "
            f"expected {expected[:12]}, got {actual[:12]}"
        )


class BlockConversionError(SupplierBatchError):
    """A business row contains a value that cannot be converted to its field type."""

    def __init__(
        self,
        block_id: str,
        row_index: int,
        field: str,
        value: object,
        reason: str,
        row: dict | None = None,
    ):
        self.block_id = block_id
        self.row_index = row_index
        self.field = field
        self.value = value
        self.reason = reason
        self.row = row
        raw_value = value if isinstance(value, str) else repr(value)
        super().__init__(
            f"block {block_id} row #{row_index} field {field!r} "
            f"cannot convert value {raw_value!r}: {reason}"
        )


class QuorumNotComplete(SupplierBatchError):
    """A version cannot be published because its block set is not fully confirmed."""

    def __init__(self, file_id: str, version: str, missing: list[dict]):
        self.file_id = file_id
        self.version = version
        self.missing = missing
        details = ", ".join(f"{item['block_id']}({item['status']})" for item in missing)
        super().__init__(
            f"version {file_id}/{version} is not complete; unconfirmed blocks: {details}"
        )


class OuterAckLost(SupplierBatchError):
    """Simulation hook: the outer layer exited after the block commit but before the ack.

    Raised by crash-injection hooks in tests and the demo worker. The database
    transaction (business rows + receipt) has already committed when this is
    raised, so recovery must reconcile from durable state instead of redoing
    the block blindly.
    """
