"""Pure migration rules: approval resolution, reconciliation, delivery gate.

The rules implement the exact business constraints from the task statement:

* Each segment's writable code comes from **its own** old-version control
  value read out of its own source file -- a shared new standard value never
  lets one vendor's approval leak into another segment (乙 rule).
* Repeated declarations of the same physical object are reconciled by the
  intersection of the segments' real approval sets (甲: ``{4} ∩ {4,7} = {4}``).
* Two associated segments with disjoint singleton approvals (``{4}`` and
  ``{7}``) can each produce a standalone old archive, but one joint migration
  delivery cannot publish both (``D-ASSOC`` gate).
* The old authorization's private-creator position collides numerically with
  an unrelated attribute in the new library; wiring is planned only at the
  sign-off-designated alternative position.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .model import (
    RecordRole,
    ScenarioConfig,
    SegmentSpec,
)
from .source import SourceDocument
from .tags import TagPath, group_of, tag_hex


class RuleError(Exception):
    pass


class ReconciliationError(RuleError):
    pass


class JointDeliveryBlocked(RuleError):
    pass


@dataclass
class SegmentDecision:
    segment: SegmentSpec
    control_read: str
    control_matches: bool
    approved: frozenset[int]
    source_code_read: int | None
    creator_matches_source: bool
    chosen_code: int
    basis: str
    warnings: list[str] = field(default_factory=list)

    @property
    def segment_id(self) -> str:
        return self.segment.segment_id

    @property
    def record_id(self) -> str:
        return self.segment.record_id


@dataclass
class Reconciliation:
    physical_object_id: str
    member_segment_ids: list[str]
    common_codes: frozenset[int]
    code: int
    rationale: str


@dataclass
class LegacyEdit:
    path: TagPath
    vr: str
    value: Any
    reason: str
    kind: str  # writeback | wiring


@dataclass
class CollisionReport:
    auth_id: str
    position: tuple[int, int]
    auth_creator: str
    library_creator: str
    library_attribute: int
    library_name: str
    unrelated_owner: str

    @property
    def position_text(self) -> str:
        group, slot = self.position
        return f"({group:04X},{slot:02X})"


@dataclass
class DeliveryGateResult:
    delivery_id: str
    linkage: str
    segment_ids: list[str]
    approved_sets: dict[str, frozenset[int]]
    common_codes: frozenset[int]
    publishable_joint: bool
    reason: str
    standalone_allowed: bool = True


@dataclass
class RecordPlan:
    record_id: str
    role: RecordRole
    decisions: list[SegmentDecision] = field(default_factory=list)
    legacy_edits: list[LegacyEdit] = field(default_factory=list)
    status: str = "MIGRATED"
    collision: CollisionReport | None = None
    gate: DeliveryGateResult | None = None
    reconciliation: Reconciliation | None = None
    notes: list[str] = field(default_factory=list)


def creator_slot_for_leaf(locator: TagPath) -> tuple[int, int]:
    """Return ``(group, creator_slot)`` that owns a leaf locator's block."""
    leaf_tag = locator[-1]
    leaf_tag = leaf_tag[0] if isinstance(leaf_tag, tuple) else leaf_tag
    element = leaf_tag & 0xFFFF
    return group_of(leaf_tag), (element >> 8) & 0xFF


def evaluate_segment(
    segment: SegmentSpec,
    doc: SourceDocument,
    config: ScenarioConfig,
    option_vr: str,
) -> SegmentDecision:
    """Read one segment's own control value and resolve its writeback code."""
    control_raw = doc.read(segment.control_locator, segment.control_vr)
    control_read = str(control_raw).strip()
    control_matches = control_read == segment.control_value

    policy = config.policy(segment.vendor, control_read)
    approved = frozenset(policy.approved_codes)
    manifest_approved = frozenset(segment.approved_codes)
    if approved != manifest_approved:
        raise RuleError(
            f"Segment {segment.segment_id}: control policy approves "
            f"{sorted(approved)} but manifest declares {sorted(manifest_approved)}"
        )
    if not control_matches:
        raise RuleError(
            f"Segment {segment.segment_id}: source control value "
            f"{control_read!r} != expected {segment.control_value!r}"
        )

    source_code = doc.read(segment.locator, option_vr)
    source_code = int(source_code) if source_code is not None else None

    group, slot = creator_slot_for_leaf(segment.locator)
    declared = doc.creator_at(group, slot)
    creator_matches = declared is not None and declared.creator == segment.creator
    if not creator_matches:
        actual = declared.creator if declared else None
        raise RuleError(
            f"Segment {segment.segment_id}: source file declares creator "
            f"{actual!r} at {tag_hex((group << 16) | (0x0000 | slot))}, "
            f"device sheet requires {segment.creator!r}"
        )

    warnings: list[str] = []
    if source_code is not None and source_code in approved:
        chosen = source_code
        basis = (
            f"own control {control_read} approves {sorted(approved)}; "
            f"source code {source_code} is approved"
        )
    elif segment.preferred_code is not None and segment.preferred_code in approved:
        chosen = segment.preferred_code
        basis = f"preferred writeback {chosen} in own approval {sorted(approved)}"
    else:
        chosen = sorted(approved)[0]
        warnings.append(
            f"source code {source_code} not in approval {sorted(approved)}; "
            f"falling back to {chosen}"
        )
        basis = f"fallback to first approved code {chosen}"

    return SegmentDecision(
        segment=segment,
        control_read=control_read,
        control_matches=control_matches,
        approved=approved,
        source_code_read=source_code,
        creator_matches_source=creator_matches,
        chosen_code=chosen,
        basis=basis,
        warnings=warnings,
    )


def reconcile_physical_object(
    object_id: str, decisions: list[SegmentDecision]
) -> Reconciliation:
    """Intersect the approvals of repeated declarations of one physical item."""
    if not decisions:
        raise ReconciliationError(f"No declarations for physical object {object_id}")
    common = set(decisions[0].approved)
    for decision in decisions[1:]:
        common &= set(decision.approved)
    if not common:
        raise ReconciliationError(
            f"Physical object {object_id}: approval intersection is empty"
        )
    ordered = sorted(common)
    code = ordered[0]
    if len(ordered) > 1:
        preferred = [
            d.segment.preferred_code
            for d in decisions
            if d.segment.preferred_code in common
        ]
        if preferred:
            code = preferred[0]
    sets_text = " ∩ ".join(
        "{" + ",".join(str(c) for c in sorted(d.approved)) + "}" for d in decisions
    )
    return Reconciliation(
        physical_object_id=object_id,
        member_segment_ids=[d.segment_id for d in decisions],
        common_codes=frozenset(common),
        code=code,
        rationale=(
            f"repeated declarations of {object_id}: {sets_text} -> "
            f"common approved code {code}; full-file reopen may only hand "
            f"back {code}"
        ),
    )


def evaluate_delivery_gate(
    delivery_id: str,
    linkage: str,
    decisions: list[SegmentDecision],
) -> DeliveryGateResult:
    """Gate a joint migration delivery built from several segment decisions."""
    approved_sets = {d.segment_id: d.approved for d in decisions}
    common: set[int] | None = None
    for approved in approved_sets.values():
        common = set(approved) if common is None else common & set(approved)
    common_codes = frozenset(common or set())

    if linkage == "duplicate_physical":
        publishable = bool(common_codes)
        reason = (
            f"duplicate physical declarations reconcile via intersection "
            f"{sorted(common_codes)}"
        )
    else:  # associated_exclusive (and any joint associated group)
        publishable = bool(common_codes)
        if publishable:
            reason = f"associated segments share approved code(s) {sorted(common_codes)}"
        else:
            reason = (
                "associated segments have disjoint exclusive approvals "
                + " vs ".join(
                    f"{sid}={sorted(codes)}" for sid, codes in approved_sets.items()
                )
                + "; each segment can export alone but the joint delivery "
                "cannot publish both"
            )
    return DeliveryGateResult(
        delivery_id=delivery_id,
        linkage=linkage,
        segment_ids=[d.segment_id for d in decisions],
        approved_sets=approved_sets,
        common_codes=common_codes,
        publishable_joint=publishable,
        reason=reason,
        standalone_allowed=True,
    )


def detect_collision(config: ScenarioConfig) -> CollisionReport | None:
    """Confirm the old-auth position number clashes with the new library."""
    directive = config.directive
    for auth in config.authorizations:
        if auth.role != "legacy_colliding":
            continue
        occupant = next(
            (p for p in config.library_positions if p.key == auth.position_key),
            None,
        )
        if occupant is None:
            continue
        if directive is not None and directive.colliding_key != auth.position_key:
            raise RuleError(
                "Directive colliding position does not match legacy authorization"
            )
        return CollisionReport(
            auth_id=auth.auth_id,
            position=auth.position_key,
            auth_creator=auth.creator,
            library_creator=occupant.creator,
            library_attribute=occupant.attribute_tag,
            library_name=occupant.attribute_name,
            unrelated_owner=occupant.owner,
        )
    return None


def build_record_plan(
    config: ScenarioConfig,
    record: RecordSpec,
    doc: SourceDocument,
    gate_results: dict[str, DeliveryGateResult] | None = None,
) -> RecordPlan:
    """Build the per-record legacy edits and migration status."""
    plan = RecordPlan(record_id=record.record_id, role=record.role)

    if record.role == RecordRole.INSUFFICIENT_LICENSE:
        plan.status = "INSUFFICIENT_LICENSE"
        plan.notes.append(record.license_reason or "license insufficient")
        return plan

    if record.role == RecordRole.REFERENCE:
        plan.status = "UNTOUCHED"
        return plan

    option_vr_by_segment: dict[str, str] = {}
    for mapping in config.mappings_for_record(record.record_id):
        option_vr_by_segment[mapping.locator] = mapping.vr

    decisions: list[SegmentDecision] = []
    for segment in config.segments_for_record(record.record_id):
        mapping = next(
            (m for m in config.mappings_for_record(record.record_id)
             if m.locator == segment.locator),
            None,
        )
        option_vr = mapping.vr if mapping else "US"
        decision = evaluate_segment(segment, doc, config, option_vr)
        if mapping is not None and not set(decision.approved) <= set(mapping.writable_legacy):
            raise RuleError(
                f"Segment {segment.segment_id}: real approval "
                f"{sorted(decision.approved)} is outside the device sheet's "
                f"writable legacy options {list(mapping.writable_legacy)}"
            )
        decisions.append(decision)
    plan.decisions = decisions

    # Physical-object reconciliation within this record (甲 device + accessory).
    object_groups: dict[str, list[SegmentDecision]] = {}
    for decision in decisions:
        obj = decision.segment.physical_object_id
        if obj:
            object_groups.setdefault(obj, []).append(decision)

    reconciled_paths: dict[TagPath, int] = {}
    for object_id, group_decisions in object_groups.items():
        if len(group_decisions) > 1:
            reconciliation = reconcile_physical_object(object_id, group_decisions)
            plan.reconciliation = reconciliation
            for decision in group_decisions:
                reconciled_paths[decision.segment.locator] = reconciliation.code
                plan.notes.append(reconciliation.rationale)
        else:
            decision = group_decisions[0]
            reconciled_paths[decision.segment.locator] = decision.chosen_code

    for decision in decisions:
        code = reconciled_paths.get(decision.segment.locator, decision.chosen_code)
        plan.legacy_edits.append(
            LegacyEdit(
                path=decision.segment.locator,
                vr="US",
                value=code,
                reason=(
                    f"writeback {code} for {decision.segment_id}: {decision.basis}"
                ),
                kind="writeback",
            )
        )

    # Firmware-authorization wiring at the sign-off-designated position only.
    collision = detect_collision(config)
    plan.collision = collision
    if config.directive is not None and record.wiring_required:
        directive = config.directive
        if collision is not None:
            plan.notes.append(
                f"collision confirmed at {collision.position_text}: old auth "
                f"creator {collision.auth_creator!r} shares the slot with new "
                f"library unrelated attribute {tag_hex(collision.library_attribute)}"
            )
        plan.legacy_edits.append(
            LegacyEdit(
                path=(directive.wiring_tag,),
                vr=directive.wiring_vr,
                value=directive.wiring_value,
                reason=(
                    f"authorized wiring at designated position "
                    f"({directive.designated_group:04X},"
                    f"{directive.designated_slot:02X}) tag "
                    f"{tag_hex(directive.wiring_tag)}; colliding position "
                    f"({directive.colliding_group:04X},"
                    f"{directive.colliding_slot:02X}) is never written"
                ),
                kind="wiring",
            )
        )

    # Delivery gate outcome for blocked associated batches.
    for decision in decisions:
        delivery_id = decision.segment.delivery_id
        if delivery_id and gate_results and delivery_id in gate_results:
            gate = gate_results[delivery_id]
            plan.gate = gate
            if not gate.publishable_joint and decision.segment.linkage == "associated_exclusive":
                plan.status = "BLOCKED_DELIVERY_CONFLICT"
                plan.notes.append(gate.reason)

    if record.role == RecordRole.BLOCKED_DELIVERY:
        plan.status = "BLOCKED_DELIVERY_CONFLICT"
    elif plan.status != "BLOCKED_DELIVERY_CONFLICT":
        plan.status = "MIGRATED"

    return plan


def compute_delivery_gates(config: ScenarioConfig) -> dict[str, DeliveryGateResult]:
    """Evaluate every delivery that groups multiple segments across records."""
    gates: dict[str, DeliveryGateResult] = {}
    by_delivery: dict[str, list[SegmentSpec]] = {}
    for segment in config.segments:
        if segment.delivery_id:
            by_delivery.setdefault(segment.delivery_id, []).append(segment)

    # Decisions require source documents; the archive fills them via
    # :func:`gate_from_decisions`.  Here we only build the static grouping.
    return gates


def gate_from_decisions(
    config: ScenarioConfig,
    delivery_id: str,
    decisions_by_segment: dict[str, SegmentDecision],
) -> DeliveryGateResult:
    segments = [s for s in config.segments if s.delivery_id == delivery_id]
    linkage = next((s.linkage for s in segments if s.linkage), "associated_exclusive")
    decisions = [decisions_by_segment[s.segment_id] for s in segments]
    return evaluate_delivery_gate(delivery_id, linkage, decisions)
