"""Deterministic adjudication of autogenerate candidates.

Adjudication turns an autogenerate :class:`~alembic.operations.ops.UpgradeOps`
stream into a list of :class:`CandidateAction` objects.  Every candidate
carries four pieces of provenance:

* the team that owns the object (accurate attribution);
* the exact grant version in force (authorization pin);
* the real reflected structure the decision was made on (evidence);
* the scope the object lives in (scope credential).

A :class:`GovernanceReport` freezes those candidates into checksummed,
replayable JSON.  The same pin plus the same snapshot always produces
the same report checksum, so an old report can be reviewed against the
results obtained at the time it was written.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any
from typing import TYPE_CHECKING

from ... import autogenerate
from ...autogenerate import api
from ...operations import ops
from .authorization import AuthorizationPin
from .authorization import digest
from .errors import MixedScopeError
from .errors import ReportReplayError
from .scope import qualified_name
from .snapshot import GovernedReview
from .snapshot import reflect_governed_scope

if TYPE_CHECKING:
    from sqlalchemy.sql.schema import Table

    from ...migration import MigrationContext
    from ...operations.ops import MigrateOperation
    from .authorization import AuthorizationRegistry
    from .authorization import Grant
    from .scope import ScopeGate
    from .snapshot import SchemaSnapshot
    from .snapshot import TableEvidence

#: decision labels
IN_SCOPE = "in_scope"
OUT_OF_SCOPE = "rejected_out_of_scope"


@dataclass(frozen=True)
class CandidateAction:
    """One adjudicated candidate with full provenance."""

    kind: str
    schema: str | None
    table_name: str
    object_name: str | None
    owner: str
    decision: str
    reason: str
    authorization: AuthorizationPin
    snapshot_checksum: str
    table_checksum: str | None
    structural_signature: dict[str, object]
    candidate_checksum: str

    @property
    def qualified_target(self) -> str:
        target = qualified_name(self.schema, self.table_name)
        if self.object_name and self.object_name != self.table_name:
            target = f"{target}#{self.object_name}"
        return target

    def as_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "schema": self.schema,
            "table_name": self.table_name,
            "object_name": self.object_name,
            "qualified_target": self.qualified_target,
            "owner": self.owner,
            "decision": self.decision,
            "reason": self.reason,
            "authorization": {
                "grant_id": self.authorization.grant_id,
                "version": self.authorization.version,
                "digest": self.authorization.digest,
            },
            "snapshot_checksum": self.snapshot_checksum,
            "table_checksum": self.table_checksum,
            "structural_signature": self.structural_signature,
            "candidate_checksum": self.candidate_checksum,
        }


@dataclass(frozen=True)
class GovernanceReport:
    """A frozen, single-scope governance report."""

    report_id: str
    produced_at: str
    authorization: AuthorizationPin
    scope_owner: str
    namespaces: tuple[str | None, ...]
    snapshot_checksum: str
    reflection: dict[str, object]
    candidates: tuple[CandidateAction, ...]
    report_checksum: str

    @property
    def in_scope_candidates(self) -> tuple[CandidateAction, ...]:
        return tuple(c for c in self.candidates if c.decision == IN_SCOPE)

    @property
    def rejected_candidates(self) -> tuple[CandidateAction, ...]:
        return tuple(c for c in self.candidates if c.decision == OUT_OF_SCOPE)

    def as_dict(self) -> dict[str, object]:
        return {
            "report_id": self.report_id,
            "produced_at": self.produced_at,
            "authorization": {
                "grant_id": self.authorization.grant_id,
                "version": self.authorization.version,
                "digest": self.authorization.digest,
            },
            "scope_owner": self.scope_owner,
            "namespaces": list(self.namespaces),
            "snapshot_checksum": self.snapshot_checksum,
            "reflection": self.reflection,
            "candidates": [
                candidate.as_dict() for candidate in self.candidates
            ],
            "report_checksum": self.report_checksum,
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.as_dict(), indent=indent, ensure_ascii=False)


# ----------------------------------------------------------------------
# op walking
# ----------------------------------------------------------------------


def _column_type_text(column: Any) -> str:
    try:
        return column.type.compile()
    except AttributeError:
        return repr(column.type)


def _table_signature(table: Table) -> dict[str, object]:
    return {
        "schema": table.schema,
        "table_name": table.name,
        "columns": [
            {
                "name": column.name,
                "type": _column_type_text(column),
                "nullable": column.nullable,
                "primary_key": column.primary_key,
                "server_default": (
                    str(column.server_default.arg)
                    if column.server_default is not None
                    else None
                ),
            }
            for column in table.c
            if not column.system
        ],
    }


def _alter_aspects(operation: ops.AlterColumnOp) -> dict[str, object]:
    aspects: dict[str, object] = {}
    if operation.modify_type is not None:
        aspects["modify_type"] = operation.modify_type.compile()
    if operation.modify_nullable is not None:
        aspects["modify_nullable"] = operation.modify_nullable
    if operation.modify_server_default is not False:
        aspects["modify_server_default"] = str(operation.modify_server_default)
    if operation.modify_name is not None:
        aspects["modify_name"] = operation.modify_name
    if operation.modify_comment is not False:
        aspects["modify_comment"] = operation.modify_comment
    return aspects


def _walk_operations(
    upgrade_ops: ops.UpgradeOps,
) -> list[tuple[str, str | None, str, str | None, MigrateOperation]]:
    """Flatten an UpgradeOps tree.

    Yields ``(kind, schema, table, object, op)`` tuples.
    """

    flattened: list[
        tuple[str, str | None, str, str | None, MigrateOperation]
    ] = []
    for operation in upgrade_ops.ops:
        if isinstance(operation, ops.CreateTableOp):
            flattened.append(
                (
                    "add_table",
                    operation.schema,
                    operation.table_name,
                    operation.table_name,
                    operation,
                )
            )
        elif isinstance(operation, ops.DropTableOp):
            flattened.append(
                (
                    "remove_table",
                    operation.schema,
                    operation.table_name,
                    operation.table_name,
                    operation,
                )
            )
        elif isinstance(operation, ops.ModifyTableOps):
            for inner in operation.ops:
                flattened.append(
                    _describe_inner_op(
                        inner, operation.schema, operation.table_name
                    )
                )
        elif isinstance(operation, (ops.CreateIndexOp, ops.DropIndexOp)):
            kind = (
                "add_index"
                if isinstance(operation, ops.CreateIndexOp)
                else "remove_index"
            )
            flattened.append(
                (
                    kind,
                    operation.schema,
                    operation.table_name,
                    operation.index_name,
                    operation,
                )
            )
        else:
            flattened.append(
                (
                    "other",
                    getattr(operation, "schema", None),
                    getattr(
                        operation,
                        "table_name",
                        operation.__class__.__name__,
                    ),
                    None,
                    operation,
                )
            )
    return flattened


def _describe_inner_op(
    operation: MigrateOperation, schema: str | None, table_name: str
) -> tuple[str, str | None, str, str | None, MigrateOperation]:
    if isinstance(operation, ops.AddColumnOp):
        return (
            "add_column",
            schema,
            table_name,
            operation.column.name,
            operation,
        )
    if isinstance(operation, ops.DropColumnOp):
        return (
            "remove_column",
            schema,
            table_name,
            operation.column_name,
            operation,
        )
    if isinstance(operation, ops.AlterColumnOp):
        return (
            "alter_column",
            schema,
            table_name,
            operation.column_name,
            operation,
        )
    if isinstance(operation, ops.CreateIndexOp):
        return (
            "add_index",
            schema,
            table_name,
            operation.index_name,
            operation,
        )
    if isinstance(operation, ops.DropIndexOp):
        return (
            "remove_index",
            schema,
            table_name,
            operation.index_name,
            operation,
        )
    if isinstance(operation, ops.AddConstraintOp):
        return (
            "add_constraint",
            schema,
            table_name,
            operation.constraint_name,
            operation,
        )
    if isinstance(operation, ops.DropConstraintOp):
        return (
            "drop_constraint",
            schema,
            table_name,
            operation.constraint_name,
            operation,
        )
    return "other", schema, table_name, None, operation


# ----------------------------------------------------------------------
# adjudication
# ----------------------------------------------------------------------


def _structural_signature(
    kind: str,
    operation: MigrateOperation,
    evidence: TableEvidence | None,
) -> dict[str, object]:
    signature: dict[str, object] = {"kind": kind}
    if isinstance(operation, (ops.CreateTableOp, ops.DropTableOp)):
        signature["table"] = _table_signature(operation.to_table())
    elif isinstance(operation, ops.AddColumnOp):
        column = operation.column
        signature["column"] = {
            "name": column.name,
            "type": _column_type_text(column),
            "nullable": column.nullable,
        }
    elif isinstance(operation, ops.DropColumnOp):
        signature["column_name"] = operation.column_name
    elif isinstance(operation, ops.AlterColumnOp):
        signature["column_name"] = operation.column_name
        signature["changes"] = _alter_aspects(operation)
    else:
        signature["repr"] = repr(operation)
    if evidence is not None:
        signature["reflected_columns"] = [
            {
                "name": name,
                "type": type_text,
                "nullable": nullable,
                "primary_key": primary_key,
                "server_default": server_default,
            }
            for name, type_text, nullable, primary_key, server_default in (
                evidence.columns
            )
        ]
    return signature


def _make_candidate(
    kind: str,
    schema: str | None,
    table_name: str,
    object_name: str | None,
    operation: MigrateOperation,
    review: GovernedReview,
) -> CandidateAction:
    gate: ScopeGate = review.gate
    snapshot: SchemaSnapshot = review.snapshot
    evidence = snapshot.tables.get((schema, table_name))

    allowed = gate.covers_namespace(schema)
    decision = IN_SCOPE if allowed else OUT_OF_SCOPE
    if allowed:
        reason = (
            f"{qualified_name(schema, table_name)} is inside grant "
            f"{gate.pin.grant_id} v{gate.pin.version} owned by {gate.owner}"
        )
    else:
        reason = (
            f"{qualified_name(schema, table_name)} is outside grant "
            f"{gate.pin.grant_id} v{gate.pin.version}; it belongs to another "
            "team and must not be emitted by this report"
        )

    structural = _structural_signature(kind, operation, evidence)
    candidate_checksum = digest(
        {
            "kind": kind,
            "schema": schema,
            "table_name": table_name,
            "object_name": object_name,
            "decision": decision,
            "authorization": gate.pin.__dict__,
            "table_checksum": evidence.checksum if evidence else None,
            "structural_signature": structural,
        }
    )
    return CandidateAction(
        kind=kind,
        schema=schema,
        table_name=table_name,
        object_name=object_name,
        owner=gate.owner,
        decision=decision,
        reason=reason,
        authorization=gate.pin,
        snapshot_checksum=snapshot.checksum,
        table_checksum=evidence.checksum if evidence else None,
        structural_signature=structural,
        candidate_checksum=candidate_checksum,
    )


def run_scoped_autogenerate(
    migration_context: MigrationContext,
    review: GovernedReview,
    target_metadata: Any,
) -> ops.UpgradeOps:
    """Run autogenerate confined to one approved scope.

    The review's inspector is injected into the :class:`.AutogenContext`
    so reflection served by its cache issues no new database calls.
    """

    gate = review.gate
    ctx_opts = dict(migration_context.opts)
    if any(namespace is not None for namespace in gate.namespaces):
        # scan across schemas; the gate's include_name filter keeps only
        # the namespaces the grant actually covers
        ctx_opts["include_schemas"] = True
    ctx_opts.update(
        {
            "target_metadata": target_metadata,
            "include_name": gate.include_name,
            "include_object": gate.include_object,
        }
    )
    scoped_context = migration_context.__class__.configure(
        connection=migration_context.bind,
        opts=ctx_opts,
    )
    autogen_context = api.AutogenContext(scoped_context, target_metadata)
    # share the inspector whose cache the snapshot already populated
    autogen_context.inspector = review.inspector

    upgrade_ops = ops.UpgradeOps(ops=[])
    autogenerate._produce_net_changes(autogen_context, upgrade_ops)
    return upgrade_ops


def adjudicate(
    migration_context: MigrationContext,
    gate: ScopeGate,
    target_metadata: Any,
    *,
    report_id: str | None = None,
    clock: Any = None,
) -> tuple[GovernanceReport, GovernedReview, ops.UpgradeOps]:
    """Reflect, autogenerate and adjudicate under one grant version."""

    review = reflect_governed_scope(migration_context, gate)
    upgrade_ops = run_scoped_autogenerate(
        migration_context, review, target_metadata
    )

    candidates = [
        _make_candidate(
            kind, schema, table_name, object_name, operation, review
        )
        for kind, schema, table_name, object_name, operation in (
            _walk_operations(upgrade_ops)
        )
    ]
    candidates.sort(
        key=lambda candidate: (
            candidate.schema or "",
            candidate.table_name,
            candidate.object_name or "",
            candidate.kind,
        )
    )

    snapshot = review.snapshot
    produced_at = clock() if clock is not None else snapshot.captured_at
    resolved_id = report_id or _report_id(gate.pin, snapshot.checksum)
    report_checksum = digest(
        {
            "report_id": resolved_id,
            "authorization": gate.pin.__dict__,
            "snapshot_checksum": snapshot.checksum,
            "candidates": [
                candidate.candidate_checksum for candidate in candidates
            ],
        }
    )
    report = GovernanceReport(
        report_id=resolved_id,
        produced_at=produced_at,
        authorization=gate.pin,
        scope_owner=gate.owner,
        namespaces=snapshot.namespaces,
        snapshot_checksum=snapshot.checksum,
        reflection={
            "calls": snapshot.reflection_calls,
            "sql_round_trips": snapshot.reflection_sql_round_trips,
            "structural_sql_round_trips": (
                snapshot.structural_sql_round_trips
            ),
            "by_method": snapshot.reflection_by_method,
            "full_review_call_estimate": snapshot.full_review_call_estimate,
            "full_review_sql_estimate": snapshot.full_review_sql_estimate,
            "ratio_vs_full_review": round(snapshot.reflection_ratio, 6),
            "sql_ratio_vs_full_review": round(snapshot.sql_ratio, 6),
        },
        candidates=tuple(candidates),
        report_checksum=report_checksum,
    )
    return report, review, upgrade_ops


def _report_id(pin: AuthorizationPin, snapshot_checksum: str) -> str:
    return f"gov-{pin.grant_id}-v{pin.version}-{snapshot_checksum[:12]}"


# ----------------------------------------------------------------------
# enforcement: one report, one approved scope
# ----------------------------------------------------------------------


class MigrationGuard:
    """Ensure an outgoing migration stream obeys one report's scope."""

    def __init__(self, report: GovernanceReport, gate: ScopeGate) -> None:
        if gate.pin != report.authorization:
            raise MixedScopeError(
                "guard gate does not match the report's authorization pin"
            )
        self.report = report
        self.gate = gate
        self._allowed_targets = {
            (candidate.schema, candidate.table_name)
            for candidate in report.in_scope_candidates
        }

    def inspect_upgrade_ops(self, upgrade_ops: ops.UpgradeOps) -> None:
        """Raise :class:`MixedScopeError` on any ungoverned operation.

        An operation is accepted only when it (a) lives inside the
        report's single approved scope and (b) targets a table that the
        report produced an in-scope candidate for.  An in-scope table
        with no backing candidate is still refused, so no migration can
        ride along on a report that never adjudicated it.
        """

        for kind, schema, table_name, object_name, _op in _walk_operations(
            upgrade_ops
        ):
            if not self.gate.covers_namespace(schema):
                raise MixedScopeError(
                    f"candidate {kind} on "
                    f"{qualified_name(schema, table_name)}"
                    + (f"#{object_name}" if object_name else "")
                    + " is outside the single approved scope of report "
                    f"{self.report.report_id} "
                    f"({self.report.authorization.grant_id} "
                    f"v{self.report.authorization.version})"
                )
            if (schema, table_name) not in self._allowed_targets:
                raise MixedScopeError(
                    f"candidate {kind} on "
                    f"{qualified_name(schema, table_name)} has no in-scope "
                    f"candidate in report {self.report.report_id}"
                )

    def assert_single_scope(self) -> None:
        """Verify the report itself contains exactly one scope credential."""

        pins = {
            candidate.authorization for candidate in self.report.candidates
        }
        owners = {candidate.owner for candidate in self.report.candidates}
        if len(pins) > 1 or len(owners) > 1:
            raise MixedScopeError(
                "report mixes authorization versions or owners; one report "
                "may apply only one approved scope"
            )
        rejected = self.report.rejected_candidates
        if rejected:
            raise MixedScopeError(
                "report contains rejected out-of-scope candidates; issue "
                "them under their owning team's grant instead: "
                + ", ".join(
                    candidate.qualified_target for candidate in rejected
                )
            )


# ----------------------------------------------------------------------
# serialization and replay
# ----------------------------------------------------------------------


def report_to_dict(report: GovernanceReport) -> dict[str, object]:
    return report.as_dict()


def write_report(report: GovernanceReport, path: str) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(report.to_json())


def report_from_dict(payload: dict[str, object]) -> GovernanceReport:
    pin_payload = payload["authorization"]
    pin = AuthorizationPin(
        grant_id=pin_payload["grant_id"],
        version=pin_payload["version"],
        digest=pin_payload["digest"],
    )
    candidates = tuple(
        CandidateAction(
            kind=candidate["kind"],
            schema=candidate["schema"],
            table_name=candidate["table_name"],
            object_name=candidate["object_name"],
            owner=candidate["owner"],
            decision=candidate["decision"],
            reason=candidate["reason"],
            authorization=AuthorizationPin(
                grant_id=candidate["authorization"]["grant_id"],
                version=candidate["authorization"]["version"],
                digest=candidate["authorization"]["digest"],
            ),
            snapshot_checksum=candidate["snapshot_checksum"],
            table_checksum=candidate["table_checksum"],
            structural_signature=candidate["structural_signature"],
            candidate_checksum=candidate["candidate_checksum"],
        )
        for candidate in payload["candidates"]
    )
    report = GovernanceReport(
        report_id=payload["report_id"],
        produced_at=payload["produced_at"],
        authorization=pin,
        scope_owner=payload["scope_owner"],
        namespaces=tuple(payload["namespaces"]),
        snapshot_checksum=payload["snapshot_checksum"],
        reflection=dict(payload["reflection"]),
        candidates=candidates,
        report_checksum=payload["report_checksum"],
    )
    _verify_report_checksum(report)
    return report


def load_report(path: str) -> GovernanceReport:
    with open(path, encoding="utf-8") as handle:
        return report_from_dict(json.load(handle))


def _verify_report_checksum(report: GovernanceReport) -> None:
    expected = digest(
        {
            "report_id": report.report_id,
            "authorization": report.authorization.__dict__,
            "snapshot_checksum": report.snapshot_checksum,
            "candidates": [
                candidate.candidate_checksum for candidate in report.candidates
            ],
        }
    )
    if expected != report.report_checksum:
        raise ReportReplayError(
            f"report {report.report_id} checksum does not match its contents"
        )
    for candidate in report.candidates:
        expected_candidate = digest(
            {
                "kind": candidate.kind,
                "schema": candidate.schema,
                "table_name": candidate.table_name,
                "object_name": candidate.object_name,
                "decision": candidate.decision,
                "authorization": candidate.authorization.__dict__,
                "table_checksum": candidate.table_checksum,
                "structural_signature": candidate.structural_signature,
            }
        )
        if expected_candidate != candidate.candidate_checksum:
            raise ReportReplayError(
                f"candidate {candidate.qualified_target} checksum does not "
                "match its stored provenance"
            )


def verify_historical_report(report: GovernanceReport) -> None:
    """Offline replay: validate internal consistency of a stored report."""

    _verify_report_checksum(report)
    pins = {candidate.authorization for candidate in report.candidates}
    if pins and pins != {report.authorization}:
        raise ReportReplayError(
            f"report {report.report_id} mixes authorization pins"
        )


def replay_against_database(
    report: GovernanceReport,
    registry: AuthorizationRegistry,
    migration_context: MigrationContext,
    target_metadata: Any,
) -> GovernanceReport:
    """Replay a stored report against the current database.

    The grant version pinned by the old report is re-resolved (digest
    checked) and the whole adjudication is rerun; any drift in
    authorization or reflected structure raises
    :class:`ReportReplayError` with the first divergent checksum.
    """

    grant: Grant = registry.resolve(report.authorization)
    from .scope import ScopeGate

    gate = ScopeGate(grant)
    rerun, _review, _ops = adjudicate(
        migration_context,
        gate,
        target_metadata,
        report_id=report.report_id,
        clock=lambda: report.produced_at,
    )
    if rerun.report_checksum != report.report_checksum:
        raise ReportReplayError(
            f"report {report.report_id} no longer replays verbatim: stored "
            f"checksum {report.report_checksum[:12]}, current "
            f"{rerun.report_checksum[:12]}"
        )
    return rerun


__all__ = [
    "CandidateAction",
    "GovernanceReport",
    "MigrationGuard",
    "OUT_OF_SCOPE",
    "IN_SCOPE",
    "adjudicate",
    "load_report",
    "replay_against_database",
    "report_from_dict",
    "report_to_dict",
    "run_scoped_autogenerate",
    "verify_historical_report",
    "write_report",
]
