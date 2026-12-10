"""Claims migration ledger for legacy XLS intake and weighted detail allocation.

Public entry points::

    from claims_ledger import (
        allocate_cents, allocate_yuan, Ledger, run_demo, extract_workbook,
        read_workbook, write_all_reports,
    )

The package implements exact cent-balanced allocation with the residual cent
assigned to the earliest source detail, empty amount cells held as pending
confirmation, same-period duplicate intake deduplication, per-group publish
and all-zero-weight suspension, immutable historical snapshots and
cross-month corrections attributed to their designated original period.
"""

from __future__ import annotations

from .allocate import Allocation, ZeroWeightGroupError, allocate_cents, allocate_yuan
from .ingest import InboxRegistry
from .ledger import Ledger, PublishResult, postings_for_group
from .models import (
    Correction,
    GroupSource,
    GroupState,
    LedgerSnapshot,
    PendingAmount,
    Posting,
    Receipt,
    CellRef,
    DetailSpec,
    ZeroWeightApproval,
)
from .money import format_yuan, to_cents
from .reports import write_all_reports, write_csv, write_xlsx
from .scenario import DemoResult, run_demo
from .tables import WorkbookExtraction, extract_workbook, parse_corrections
from .xls_reader import read_workbook

__version__ = "1.0.0"

__all__ = [
    "__version__",
    "Allocation",
    "ZeroWeightGroupError",
    "allocate_cents",
    "allocate_yuan",
    "InboxRegistry",
    "Ledger",
    "PublishResult",
    "postings_for_group",
    "Correction",
    "GroupSource",
    "GroupState",
    "LedgerSnapshot",
    "PendingAmount",
    "Posting",
    "Receipt",
    "CellRef",
    "DetailSpec",
    "ZeroWeightApproval",
    "format_yuan",
    "to_cents",
    "write_all_reports",
    "write_csv",
    "write_xlsx",
    "DemoResult",
    "run_demo",
    "WorkbookExtraction",
    "extract_workbook",
    "parse_corrections",
    "read_workbook",
]
