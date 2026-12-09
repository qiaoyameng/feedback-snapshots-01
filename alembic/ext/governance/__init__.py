"""Scoped, version-pinned governance for autogenerate.

This extension solves three governance failures that arise when more
than one team shares a database:

1. Two teams owning same-named tables in different namespaces, where a
   plain autogenerate run would list the other team's table for
   removal and silently skip the table the local team actually owns.
2. A report written while the approval grant was being re-versioned,
   ending up with half of its candidates justified under the old
   grant and half under the new one.
3. A migration stream that mixes two approved scopes in one report.

The workflow is::

    registry = AuthorizationRegistry()
    registry.register_grant(
        Grant(
            grant_id="payments",
            version=1,
            scope=AuthorizationScope(
                owner="payments-team",
                namespaces=frozenset({None, "payments"}),
            ),
            issued_at="2026-12-01T00:00:00Z",
        )
    )
    registry.freeze()

    gate = ScopeGate(
        registry.get_grant("payments", 1)
    )
    report, review, upgrade_ops = adjudicate(
        migration_context, gate, target_metadata
    )

Every :class:`~.adjudication.CandidateAction` in ``report`` carries its
owner, the exact grant version (with content digest), the real
reflected table structure and the scope it belongs to.  Reports are
checksummed and can be replayed verbatim later, and
:class:`~.adjudication.MigrationGuard` refuses to let a migration
stream leave one report's single approved scope.
"""

from __future__ import annotations

from .adjudication import CandidateAction as CandidateAction
from .adjudication import GovernanceReport as GovernanceReport
from .adjudication import MigrationGuard as MigrationGuard
from .adjudication import adjudicate as adjudicate
from .adjudication import load_report as load_report
from .adjudication import replay_against_database as replay_against_database
from .adjudication import report_from_dict as report_from_dict
from .adjudication import report_to_dict as report_to_dict
from .adjudication import run_scoped_autogenerate as run_scoped_autogenerate
from .adjudication import verify_historical_report as verify_historical_report
from .adjudication import write_report as write_report
from .authorization import AuthorizationPin as AuthorizationPin
from .authorization import AuthorizationRegistry as AuthorizationRegistry
from .authorization import AuthorizationScope as AuthorizationScope
from .authorization import Grant as Grant
from .errors import GovernanceError as GovernanceError
from .errors import InvalidAuthorizationError as InvalidAuthorizationError
from .errors import MixedScopeError as MixedScopeError
from .errors import ReportReplayError as ReportReplayError
from .errors import UnknownGrantError as UnknownGrantError
from .scope import ScopeGate as ScopeGate
from .snapshot import GovernedReview as GovernedReview
from .snapshot import ReflectionBudget as ReflectionBudget
from .snapshot import SchemaSnapshot as SchemaSnapshot
from .snapshot import TableEvidence as TableEvidence
from .snapshot import reflect_governed_scope as reflect_governed_scope

__all__ = [
    "AuthorizationPin",
    "AuthorizationRegistry",
    "AuthorizationScope",
    "CandidateAction",
    "GovernanceError",
    "GovernanceReport",
    "GovernedReview",
    "Grant",
    "InvalidAuthorizationError",
    "MigrationGuard",
    "MixedScopeError",
    "ReflectionBudget",
    "ReportReplayError",
    "ScopeGate",
    "SchemaSnapshot",
    "TableEvidence",
    "UnknownGrantError",
    "adjudicate",
    "load_report",
    "reflect_governed_scope",
    "replay_against_database",
    "report_from_dict",
    "report_to_dict",
    "run_scoped_autogenerate",
    "verify_historical_report",
    "write_report",
]
