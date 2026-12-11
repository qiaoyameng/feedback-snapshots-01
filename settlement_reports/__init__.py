"""Two-exit settlement report regression built on the ``databases`` library.

Old exit: :class:`~settlement_reports.old_exit.OldScalarExit` over
``Database.fetch_val`` with the raw ``None`` / ``0`` contract.

New exit: :class:`~settlement_reports.new_exit.NewStructuredExit` reading
multiple columns and producing settlement JSON plus a reopenable
:class:`~settlement_reports.receipt.StatusReceipt`.

Local regression entry:

    .venv/bin/python scripts/run_settlement_regression.py
    .venv/bin/python -m pytest -q -o addopts= tests/test_settlement_reports.py
"""

from .batch import (
    BatchInterrupted,
    ClaimOutcome,
    DuplicateClaimError,
    run_batch_settlement,
)
from .fixtures import World, create_world, seed_batch
from .model import (
    STATUS_AMOUNT_UNKNOWN,
    STATUS_EMPTY,
    STATUS_SETTLED,
    STATUS_SETTLED_ZERO,
    GroupSettlement,
)
from .new_exit import NewStructuredExit, build_dual_exit_bundle, build_snapshot_paged_report
from .old_exit import OldScalarExit, render_legacy_scalar
from .pagination import FragmentTelemetry, KeySetFragmentReader, WindowAccumulator
from .receipt import ReceiptIdentityError, ReceiptRegistry, ReceiptStore, StatusReceipt
from .runner import (
    CheckFailure,
    CheckResult,
    RegressionOutcome,
    RunContext,
    main,
    run_regression,
)

__all__ = [
    "BatchInterrupted",
    "ClaimOutcome",
    "CheckFailure",
    "CheckResult",
    "DuplicateClaimError",
    "FragmentTelemetry",
    "GroupSettlement",
    "KeySetFragmentReader",
    "NewStructuredExit",
    "OldScalarExit",
    "ReceiptIdentityError",
    "ReceiptRegistry",
    "ReceiptStore",
    "RegressionOutcome",
    "RunContext",
    "STATUS_AMOUNT_UNKNOWN",
    "STATUS_EMPTY",
    "STATUS_SETTLED",
    "STATUS_SETTLED_ZERO",
    "StatusReceipt",
    "WindowAccumulator",
    "World",
    "build_dual_exit_bundle",
    "build_snapshot_paged_report",
    "create_world",
    "main",
    "render_legacy_scalar",
    "run_batch_settlement",
    "run_regression",
    "seed_batch",
]

__version__ = "1.0.0"
