"""SQLite reconciliation ledgers with exportable, re-openable provenance.

Two parallel SQLite databases can each expose a view named ``daily`` and yet
trace every published total back to the rows that produced it.  Report issues
are snapshotted at export time: the real database name, the underlying ledger
rows (including their SQLite ``rowid``), the exact source SQL and the issue
version are persisted both inside the database and in portable JSON exports,
so equal totals from the two databases can never be confused for the same
source.
"""

from reconcile.ledger import (
    FORMAT,
    VIEW_NAME,
    AttachedDatabase,
    DuplicateIssueError,
    ExportIssue,
    IssueNotFoundError,
    LedgerDatabase,
    ProvenanceMismatchError,
    ReconcileError,
    SourceRow,
    attach_database,
    build_ledger,
    effective_daily_database,
    explain_daily,
    export_issue_file,
    issue_fingerprint,
    list_daily_objects,
    list_databases,
    reopen_file,
    source_select,
    source_set_fingerprint,
    verify_issue,
)

__all__ = [
    "FORMAT",
    "VIEW_NAME",
    "AttachedDatabase",
    "DuplicateIssueError",
    "ExportIssue",
    "IssueNotFoundError",
    "LedgerDatabase",
    "ProvenanceMismatchError",
    "ReconcileError",
    "SourceRow",
    "attach_database",
    "build_ledger",
    "effective_daily_database",
    "explain_daily",
    "export_issue_file",
    "issue_fingerprint",
    "list_daily_objects",
    "list_databases",
    "reopen_file",
    "source_select",
    "source_set_fingerprint",
    "verify_issue",
]
