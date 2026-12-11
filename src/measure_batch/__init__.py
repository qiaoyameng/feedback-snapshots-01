"""measure_batch — versioned measurement batch ledger with provenance,
unit-conversion lineage, idempotent replay and archived-CSV reopening.

The package is deliberately dependency-free at runtime (Python standard
library only) so the acceptance harness can import it with the repository
virtualenv or a plain interpreter.
"""

from __future__ import annotations

from .csv_archive import (
    ARCHIVE_COLUMNS,
    ARCHIVE_HEADER,
    ArchiveRow,
    parse_archive_csv,
    read_archive_csv,
    render_archive_csv,
    write_archive_csv,
)
from .errors import (
    ArchiveFormatError,
    InvalidSignatureError,
    InvalidTransitionError,
    MeasureBatchError,
    RegistryChangeError,
    SourceRequiredError,
    UnknownDefinitionError,
    UnknownUnitError,
)
from .ledger import (
    BatchLedger,
    BatchRegistryLedger,
    BatchSystem,
    DeviceBatchLedger,
    MeasurementBatch,
    MeasurementBatchLedger,
    create_ledger,
)
from .models import (
    STATUS_LABELS_ZH,
    AuditEvent,
    BatchEntry,
    EntryStatus,
    FinishedOutput,
    LineageReport,
    MeasurementDocument,
    ReplayOutcome,
    ReplayReport,
)
from .scenario import StoryWorld, build_story, run_story, verify_story
from .signing import DeviceDefinition, Signer, SigningInfo, SourceProvenance
from .units import (
    CELSIUS,
    HALF_CELSIUS,
    ConversionBinding,
    ConversionRegistry,
    ConversionRule,
    RegistryChange,
    RegistryVersion,
    convert_quantity,
    normalize_number,
    normalize_unit,
)

__version__ = "1.0.0"

__all__ = [  # noqa: RUF022 - grouped by subsystem for readability
    # ledger / facade
    "BatchLedger",
    "MeasurementBatchLedger",
    "MeasurementBatch",
    "BatchSystem",
    "DeviceBatchLedger",
    "BatchRegistryLedger",
    "create_ledger",
    # registry / units
    "ConversionRegistry",
    "ConversionRule",
    "ConversionBinding",
    "RegistryVersion",
    "RegistryChange",
    "CELSIUS",
    "HALF_CELSIUS",
    "normalize_unit",
    "normalize_number",
    "convert_quantity",
    # signing / provenance
    "Signer",
    "DeviceDefinition",
    "SourceProvenance",
    "SigningInfo",
    # models
    "MeasurementDocument",
    "BatchEntry",
    "EntryStatus",
    "FinishedOutput",
    "AuditEvent",
    "ReplayOutcome",
    "ReplayReport",
    "LineageReport",
    "STATUS_LABELS_ZH",
    # csv archive
    "ArchiveRow",
    "ARCHIVE_COLUMNS",
    "ARCHIVE_HEADER",
    "parse_archive_csv",
    "read_archive_csv",
    "render_archive_csv",
    "write_archive_csv",
    # errors
    "MeasureBatchError",
    "UnknownUnitError",
    "UnknownDefinitionError",
    "InvalidSignatureError",
    "SourceRequiredError",
    "InvalidTransitionError",
    "RegistryChangeError",
    "ArchiveFormatError",
    # story
    "StoryWorld",
    "build_story",
    "run_story",
    "verify_story",
    "__version__",
]
