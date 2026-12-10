"""Convenience facade for the claims migration ledger.

The implementation lives in the :mod:`claims_ledger` package; this module
re-exports its public API so integrations can import it as
``claims_migration`` (the migration task name)::

    from claims_migration import allocate_cents, run_demo, Ledger
    from claims_migration.cli import main
"""

from __future__ import annotations

from claims_ledger import *  # noqa: F401,F403
from claims_ledger import __all__ as _PACKAGE_ALL
from claims_ledger.cli import main
from claims_ledger.allocate import Allocation, ZeroWeightGroupError, allocate_cents, allocate_yuan
from claims_ledger.ingest import InboxRegistry
from claims_ledger.ledger import Ledger, PublishResult, postings_for_group
from claims_ledger.models import (
    CellRef,
    Correction,
    DetailSpec,
    GroupSource,
    GroupState,
    LedgerSnapshot,
    PendingAmount,
    Posting,
    Receipt,
    ZeroWeightApproval,
)
from claims_ledger.money import format_yuan, to_cents
from claims_ledger.reports import write_all_reports, write_csv, write_xlsx
from claims_ledger.scenario import DemoResult, run_demo
from claims_ledger.tables import extract_workbook, parse_corrections
from claims_ledger.xls_reader import read_workbook

__all__ = list(_PACKAGE_ALL) + ["main"]

if __name__ == "__main__":
    raise SystemExit(main())
