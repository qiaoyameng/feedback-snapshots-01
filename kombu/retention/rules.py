"""Replayable retention decisions based on real read-back evidence."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from kombu.retention.model import (
    ArtifactVersion,
    BatchResult,
    CandidateEvidence,
    CopyBundle,
    CopyMember,
    Obligation,
    ObligationResult,
    OriginalDecision,
    Plan,
    ReadContract,
    ReadResult,
    RecheckReport,
    Scenario,
    VersionRecheck,
)

_DIGEST_PREFIXES = ("sha256:", "SHA256:")


@dataclass
class _ReadStats:
    bytes_read: int = 0
    reads: int = 0


def normalize_digest(value: str) -> str:
    value = value.strip()
    for prefix in _DIGEST_PREFIXES:
        if value.startswith(prefix):
            value = value[len(prefix):]
            break
    return value.lower()


def _effective_input_contract(member: CopyMember) -> str:
    return member.input_contract_id or member.contract_id


def _format_tag(payload: object) -> str | None:
    if isinstance(payload, dict):
        tag = payload.get("format_tag")
        return tag if isinstance(tag, str) else None
    return None


def _missing_keys(payload: object, contract: ReadContract) -> list[str]:
    if not isinstance(payload, dict):
        return list(contract.required_keys)
    return [key for key in contract.required_keys if key not in payload]


def read_member(
    member: CopyMember,
    role: str,
    scenario: Scenario,
    expected_digest: str,
    contract_id: str,
    stats: _ReadStats,
    runtime: str | None = None,
) -> ReadResult:
    """Read and validate one physical file under one version contract.

    ``runtime=None`` uses the runtime recorded on the copy itself.  An
    explicit runtime forces every read through that reader, which models
    an office-wide rollback to an older release.
    """
    runtime = runtime or member.runtime
    path = member.input_path if role == "input" else member.path
    expected = normalize_digest(expected_digest)
    contract = scenario.contracts.get(contract_id)

    def fail(status: str, error: str, data: bytes = b"") -> ReadResult:
        return ReadResult(
            role=role,
            path=str(path) if path is not None else "",
            contract_id=contract_id,
            runtime=runtime,
            status=status,
            bytes_read=len(data),
            digest=hashlib.sha256(data).hexdigest() if data else None,
            expected_digest=expected,
            digest_match=False,
            state=member.state,
            independent=member.independent,
            error=error,
        )

    if path is None:
        return fail("missing", "no path recorded")
    try:
        data = path.read_bytes()
    except OSError as exc:
        return fail("unreadable", str(exc))

    stats.bytes_read += len(data)
    stats.reads += 1
    digest = hashlib.sha256(data).hexdigest()

    if contract is None:
        return fail(
            "unknown-contract", f"no such contract: {contract_id}", data)
    if runtime not in contract.supported_runtimes:
        return fail(
            "runtime-unsupported",
            f"runtime {runtime!r} not in "
            f"{list(contract.supported_runtimes)!r}",
            data,
        )
    if member.state != "complete":
        return fail("partial", f"member state is {member.state!r}", data)
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return fail("parse-error", str(exc), data)

    tag = _format_tag(payload)
    if tag != contract.format_tag:
        return fail(
            "wrong-format",
            f"format_tag {tag!r} does not satisfy {contract.format_tag!r}",
            data,
        )
    missing = _missing_keys(payload, contract)
    if missing:
        return fail(
            "missing-keys", f"missing required keys: {missing!r}", data)

    digest_match = digest == expected
    return ReadResult(
        role=role,
        path=str(path),
        contract_id=contract_id,
        runtime=runtime,
        status="ok",
        bytes_read=len(data),
        digest=digest,
        expected_digest=expected,
        digest_match=digest_match,
        state=member.state,
        independent=member.independent,
        error=None if digest_match else "digest mismatch",
    )


def _candidate_for(
    scenario: Scenario, member: CopyMember, version: ArtifactVersion,
    stats: _ReadStats, runtime: str | None,
) -> CandidateEvidence:
    bundle = scenario.bundle_for(member)
    evidence = CandidateEvidence(
        member_id=member.member_id,
        bundle_id=bundle.bundle_id,
        state=member.state,
        independent=member.independent,
    )
    # Controls are deliberately read through the version's real contract.
    # A same-named file in another format must fail here and stay visible
    # in the audit instead of being mistaken for a usable copy.
    output_contract = (
        version.contract_id
        if member.is_control
        else member.contract_id
    )
    input_contract = (
        version.input_requirement.contract_id
        if member.is_control and version.input_requirement is not None
        else _effective_input_contract(member)
    )
    if version.output_required and member.path is not None:
        if member.is_control or output_contract == version.contract_id:
            evidence.output = read_member(
                member,
                "output",
                scenario,
                version.expected_digest,
                version.contract_id,
                stats,
                runtime=runtime,
            )
    if (
        version.input_requirement is not None
        and member.input_path is not None
        and (
            member.is_control
            or input_contract == version.input_requirement.contract_id
        )
    ):
        evidence.input = read_member(
            member,
            "input",
            scenario,
            version.input_requirement.expected_digest,
            version.input_requirement.contract_id,
            stats,
            runtime=runtime,
        )
    if evidence.output is None and evidence.input is None:
        evidence.reasons.append(
            "copy contract "
            f"{_effective_input_contract(member)!r} serves neither the "
            f"output contract {version.contract_id!r} nor a required input "
            "contract"
        )
    return evidence


def _read_problem(role: str, result: ReadResult | None) -> str:
    if result is None:
        return f"{role} was not read"
    if result.state != "complete":
        return f"{role} copy state is {result.state!r}"
    if not result.independent:
        return f"{role} copy is not an independent read-back"
    detail = result.error or result.status
    return f"{role} read failed ({result.status}): {detail}"


def _role_blockers(
    version: ArtifactVersion, evidence: CandidateEvidence,
) -> list[str]:
    """Problems with the roles this particular member claims to serve."""
    blockers: list[str] = []
    if evidence.state != "complete":
        blockers.append(f"copy state is {evidence.state!r}")
    if not evidence.independent:
        blockers.append("copy is not an independent read-back")
    if evidence.output is not None and not evidence.output.accepted:
        blockers.append(_read_problem("output", evidence.output))
    if evidence.input is not None and not evidence.input.accepted:
        blockers.append(_read_problem("input", evidence.input))
    return blockers


def _aggregate_blockers(
    version: ArtifactVersion, candidates: list[CandidateEvidence],
) -> list[str]:
    blockers: list[str] = []
    if version.output_required and not any(
        evidence.output_accepted for evidence in candidates
    ):
        blockers.append("no accepted output copy for the required version")
    if version.input_requirement is not None and not any(
        evidence.input_accepted for evidence in candidates
    ):
        blockers.append(
            "no accepted original-input copy for the required version")
    return blockers


def _evidence_basis(evidence: CandidateEvidence) -> str:
    parts: list[str] = []
    for role, result in (("output", evidence.output),
                         ("input", evidence.input)):
        if result is not None and result.accepted:
            parts.append(
                f"{role}={result.path} ({result.contract_id}, "
                f"sha256:{result.digest})"
            )
    return f"{evidence.bundle_id}/{evidence.member_id}: " + ", ".join(parts)


def _evaluate_obligation(
    scenario: Scenario, obligation: Obligation, stats: _ReadStats,
    runtime: str | None, original_id: str = "",
) -> ObligationResult:
    key = (obligation.artifact, obligation.version)
    if key not in scenario.versions:
        raise KeyError(
            f"obligation refers to unknown version {key[0]}@{key[1]}")
    version = scenario.versions[key]
    in_retention = obligation.retention_until >= scenario.as_of
    result = ObligationResult(
        artifact=version.artifact,
        version=version.version,
        consumer=version.consumer,
        original_id=original_id,
        retention_until=obligation.retention_until,
        in_retention=in_retention,
        satisfied=False,
        required_output=version.output_required,
        required_input=version.input_requirement is not None,
        note=version.note,
        impact=obligation.impact or version.impact,
    )
    if not in_retention:
        result.satisfied = True
        return result

    accepted = False
    for member in scenario.members():
        if member.artifact != version.artifact:
            continue
        if member.version != version.version:
            continue
        if member.is_control:
            if member.control_for == version.artifact:
                control = _candidate_for(
                    scenario, member, version, stats, runtime)
                control.reasons = (
                    control.reasons + _role_blockers(version, control))
                result.controls.append(control)
            continue
        evidence = _candidate_for(scenario, member, version, stats, runtime)
        evidence.reasons = (
            evidence.reasons + _role_blockers(version, evidence))
        result.candidates.append(evidence)
        if evidence.accepted and not evidence.reasons:
            accepted = True
        elif evidence.reasons:
            for reason in evidence.reasons:
                message = f"{member.member_id}: {reason}"
                if message not in result.blockers:
                    result.blockers.append(message)

    aggregate = _aggregate_blockers(version, result.candidates)
    result.satisfied = accepted and not aggregate
    for message in aggregate:
        if message not in result.blockers:
            result.blockers.append(message)
    if not result.satisfied:
        result.blockers.append(
            "no complete independent copy satisfies every required role")
    return result


def evaluate(
    scenario: Scenario, capacity_bytes: int | None = None,
    runtime: str | None = None,
) -> Plan:
    """Evaluate every original and, when given, allocate a cabinet batch.

    With no runtime argument each copy is read on the runtime recorded for
    that copy.  Passing a runtime forces a global reader version, including
    when it equals the default runtime.
    """
    forced_runtime = runtime
    stats = _ReadStats()
    decisions: list[OriginalDecision] = []

    for original in scenario.originals:
        results = [
            _evaluate_obligation(
                scenario,
                obligation,
                stats,
                forced_runtime,
                original_id=original.original_id,
            )
            for obligation in original.obligations
        ]
        active = [item for item in results if item.in_retention]
        blockers: list[str] = []
        basis: list[str] = []

        if not original.short_term:
            decisions.append(OriginalDecision(
                original=original,
                obligations=results,
                releasable=False,
                decision="keep",
                basis=["not a short-term original"],
            ))
            continue

        for item in active:
            if not item.satisfied:
                blockers.append(
                    f"{item.artifact}@{item.version} cannot be reconstructed"
                )
        if blockers:
            decisions.append(OriginalDecision(
                original=original,
                obligations=results,
                releasable=False,
                decision="hold",
                blockers=blockers,
                independent_evidence=False,
            ))
            continue

        for item in active:
            for evidence in item.candidates:
                if evidence.accepted and not evidence.reasons:
                    basis.append(
                        f"{_evidence_basis(evidence)} satisfies "
                        f"{item.artifact}@{item.version}"
                    )
        if not active:
            basis.append("no in-retention obligation remains")
        decisions.append(OriginalDecision(
            original=original,
            obligations=results,
            releasable=True,
            decision="release",
            basis=basis,
            independent_evidence=bool(
                not active or all(item.satisfied for item in active)
            ),
        ))

    batch = _allocate(decisions, capacity_bytes)
    return Plan(
        scenario_name=scenario.name,
        as_of=scenario.as_of,
        runtime=runtime or "per-copy",
        decisions=decisions,
        batch=batch,
    )


def _impact(item: ObligationResult) -> str:
    return item.impact or (
        f"{item.artifact}@{item.version} becomes unreadable after release"
    )


def _deferred_impact(decision: OriginalDecision) -> str:
    versions = ", ".join(
        f"{item.artifact}@{item.version}"
        for item in decision.obligations
        if item.in_retention
    )
    return (
        f"capacity deferred: original {decision.original.original_id} "
        f"({decision.original.size_bytes} bytes) still holds {versions}; "
        "no version is lost yet"
    )


def _allocate(
    decisions: list[OriginalDecision], capacity_bytes: int | None,
) -> BatchResult:
    batch = BatchResult(capacity_bytes=capacity_bytes)
    candidates: list[OriginalDecision] = []
    unevidenced: list[OriginalDecision] = []

    for decision in decisions:
        active = [
            item for item in decision.obligations if item.in_retention
        ]
        if not decision.releasable:
            batch.held.append(decision.original.original_id)
            if active:
                unmet = [item for item in active if not item.satisfied]
                batch.impacts[decision.original.original_id] = [
                    _impact(item) for item in unmet
                ]
                if unmet:
                    batch.missing_originals[
                        decision.original.original_id] = [
                        f"{item.artifact}@{item.version}" for item in unmet
                    ]
        elif not decision.independent_evidence:
            unevidenced.append(decision)
        else:
            candidates.append(decision)

    for decision in unevidenced:
        batch.held.append(decision.original.original_id)
        batch.impacts[decision.original.original_id] = [
            "not released: no independent read-back evidence was produced"
        ]

    if capacity_bytes is None:
        for decision in candidates:
            batch.released.append(decision.original.original_id)
            batch.freed_bytes += decision.original.size_bytes
        return batch

    remaining = capacity_bytes
    deferred: list[OriginalDecision] = []
    for decision in candidates:
        size = decision.original.size_bytes
        if size <= remaining:
            batch.released.append(decision.original.original_id)
            batch.freed_bytes += size
            remaining -= size
        else:
            deferred.append(decision)

    for decision in deferred:
        batch.deferred_capacity.append(decision.original.original_id)
        batch.impacts[decision.original.original_id] = [
            _deferred_impact(decision)
        ]
        batch.dependencies[decision.original.original_id] = [
            f"{item.artifact}@{item.version}"
            for item in decision.obligations
            if item.in_retention
        ]
    batch.unused_bytes = remaining
    return batch


def recheck(
    scenario: Scenario, runtime: str | None = None,
) -> RecheckReport:
    """Re-read every version and retain same-named controls for audit."""
    forced_runtime = runtime
    stats = _ReadStats()
    versions: list[VersionRecheck] = []
    controls: list[CandidateEvidence] = []
    seen: set[tuple[str, str]] = set()

    for obligation in _all_obligations(scenario):
        key = (obligation.artifact, obligation.version)
        if key in seen:
            continue
        seen.add(key)
        version = scenario.versions[key]
        in_retention = obligation.retention_until >= scenario.as_of
        item = VersionRecheck(
            artifact=version.artifact,
            version=version.version,
            consumer=version.consumer,
            retention_until=obligation.retention_until,
            in_retention=in_retention,
            contract_id=version.contract_id,
            required_output=version.output_required,
            required_input=version.input_requirement is not None,
            held_by=_originals_holding(scenario, key),
            impact=obligation.impact or version.impact,
            note=version.note,
        )

        for member in scenario.members():
            if member.artifact != version.artifact:
                continue
            if member.version != version.version:
                continue
            if member.is_control:
                evidence = _candidate_for(
                    scenario, member, version, stats, forced_runtime)
                evidence.reasons = (
                    evidence.reasons
                    + _role_blockers(version, evidence))
                item.controls.append(evidence)
                controls.append(evidence)
                continue
            evidence = _candidate_for(
                scenario, member, version, stats, forced_runtime)
            evidence.reasons = (
                evidence.reasons + _role_blockers(version, evidence))
            item.candidates.append(evidence)

        if in_retention:
            item.reconstructable = (
                not _aggregate_blockers(version, item.candidates)
                and any(
                    evidence.accepted and not evidence.reasons
                    for evidence in item.candidates
                )
            )
            if not item.reconstructable:
                item.blockers.extend(
                    _aggregate_blockers(version, item.candidates))
                for evidence in item.candidates:
                    for reason in evidence.reasons:
                        message = f"{evidence.member_id}: {reason}"
                        if message not in item.blockers:
                            item.blockers.append(message)
                item.blockers.append(
                    "no copy satisfies every required role under its own "
                    "contract"
                )
        else:
            item.reconstructable = True
        versions.append(item)

    return RecheckReport(
        scenario_name=scenario.name,
        as_of=scenario.as_of,
        runtime=runtime or "per-copy",
        versions=versions,
        controls=controls,
    )


def _originals_holding(
    scenario: Scenario, key: tuple[str, str],
) -> list[str]:
    holders: list[str] = []
    for original in scenario.originals:
        for obligation in original.obligations:
            if (obligation.artifact, obligation.version) != key:
                continue
            if obligation.retention_until < scenario.as_of:
                continue
            if original.original_id not in holders:
                holders.append(original.original_id)
    return holders


def _all_obligations(scenario: Scenario) -> list[Obligation]:
    collected: list[Obligation] = []
    for original in scenario.originals:
        for obligation in original.obligations:
            if obligation not in collected:
                collected.append(obligation)
    collected.sort(key=lambda item: (item.artifact, item.version))
    return collected


def release_original(
    scenario: Scenario, original_id: str, runtime: str | None = None,
) -> OriginalDecision:
    plan = evaluate(scenario, runtime=runtime)
    for decision in plan.decisions:
        if decision.original.original_id == original_id:
            return decision
    raise KeyError(original_id)


def _read_json(result: ReadResult | None) -> dict[str, object] | None:
    if result is None:
        return None
    return {
        "role": result.role,
        "path": result.path,
        "contract_id": result.contract_id,
        "runtime": result.runtime,
        "status": result.status,
        "bytes_read": result.bytes_read,
        "digest": result.digest,
        "expected_digest": result.expected_digest,
        "digest_match": result.digest_match,
        "accepted": result.accepted,
        "error": result.error,
    }


def _evidence_json(evidence: CandidateEvidence) -> dict[str, object]:
    return {
        "member_id": evidence.member_id,
        "bundle_id": evidence.bundle_id,
        "state": evidence.state,
        "independent": evidence.independent,
        "accepted": evidence.accepted,
        "output": _read_json(evidence.output),
        "input": _read_json(evidence.input),
        "reasons": evidence.reasons,
    }


def release_evidence(
    scenario: Scenario, original_id: str, runtime: str | None = None,
) -> dict[str, object]:
    """Produce the machine-readable release basis for one original."""
    decision = release_original(scenario, original_id, runtime=runtime)
    return {
        "original_id": original_id,
        "decision": decision.decision,
        "releasable": decision.releasable,
        "basis": decision.basis,
        "blockers": decision.blockers,
        "obligations": [
            {
                "artifact": item.artifact,
                "version": item.version,
                "satisfied": item.satisfied,
                "in_retention": item.in_retention,
                "read_back": [
                    _evidence_json(evidence)
                    for evidence in item.candidates
                ],
                "controls": [
                    _evidence_json(evidence)
                    for evidence in item.controls
                ],
            }
            for item in decision.obligations
        ],
    }


def plan_json(plan: Plan) -> dict[str, object]:
    return {
        "scenario": plan.scenario_name,
        "as_of": plan.as_of.isoformat(),
        "runtime": plan.runtime,
        "originals": [
            {
                "original_id": decision.original.original_id,
                "decision": decision.decision,
                "releasable": decision.releasable,
                "size_bytes": decision.original.size_bytes,
                "basis": decision.basis,
                "blockers": decision.blockers,
                "obligations": [
                    {
                        "artifact": item.artifact,
                        "version": item.version,
                        "in_retention": item.in_retention,
                        "satisfied": item.satisfied,
                        "blockers": item.blockers,
                        "impact": item.impact,
                    }
                    for item in decision.obligations
                ],
            }
            for decision in plan.decisions
        ],
        "batch": {
            "capacity_bytes": plan.batch.capacity_bytes,
            "released": plan.batch.released,
            "deferred_capacity": plan.batch.deferred_capacity,
            "held": plan.batch.held,
            "freed_bytes": plan.batch.freed_bytes,
            "unused_bytes": plan.batch.unused_bytes,
            "impacts": plan.batch.impacts,
            "dependencies": plan.batch.dependencies,
            "missing_originals": plan.batch.missing_originals,
        },
    }


def recheck_json(report: RecheckReport) -> dict[str, object]:
    return {
        "scenario": report.scenario_name,
        "as_of": report.as_of.isoformat(),
        "runtime": report.runtime,
        "versions": [
            {
                "artifact": item.artifact,
                "version": item.version,
                "consumer": item.consumer,
                "in_retention": item.in_retention,
                "contract_id": item.contract_id,
                "required_output": item.required_output,
                "required_input": item.required_input,
                "reconstructable": item.reconstructable,
                "blockers": item.blockers,
                "held_by": item.held_by,
                "candidates": [
                    _evidence_json(evidence)
                    for evidence in item.candidates
                ],
                "controls": [
                    _evidence_json(evidence)
                    for evidence in item.controls
                ],
            }
            for item in report.versions
        ],
    }


def describe_bundle(bundle: CopyBundle) -> str:
    return f"{bundle.bundle_id} @ {bundle.location}"
