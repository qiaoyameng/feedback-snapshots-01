"""Pure survey reconciliation and regional reporting logic.

The engine works on plain records (dataclasses) and never touches SQLite or
HTTP.  It implements the batch-wide identity rules from the survey contract:

* The survey frame supplies the denominator and the official person weights.
* Every legal ballot has a value in the closed ``[0, 100]`` range.
* Duplicate/parallel ballots for one person collapse to a single compatible
  ``(region, value)`` attribution.
* An explicit correction (a supplementary move) is the authoritative latest
  attribution; the previous region loses the person in the new issuance and
  the new region counts the person exactly once.
* Ordinary ballots asserting two or more incompatible ``(region, value)``
  pairs make the person a conflict: no adopted value/attribution exists and
  every region holding a conflicting ballot must publish an explanation and
  withhold a definite quantile.
* Frame members without any legal ballot are missing reports.  Their weights
  widen the quantile interval but their values stay undetermined.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .quantile import (
    LEGAL_VALUE_MAX,
    LEGAL_VALUE_MIN,
    coerce_weight,
    normalize_number,
    published_quantiles,
    quantile_interval_with_missing,
)

STATUS_CONFIRMED = "confirmed"
STATUS_MISSING = "missing"
STATUS_CONFLICT = "conflict"

QUANTILE_OK = "ok"
QUANTILE_EMPTY = "empty"
QUANTILE_CONFLICT = "conflict"


@dataclass(frozen=True)
class FrameRow:
    person_id: str
    region_id: str
    weight: float
    batch_id: str = ""
    batch_seq: int = 0
    ordinal: int = 0


@dataclass(frozen=True)
class Ballot:
    ballot_id: str
    person_id: str
    region_id: str
    value: float
    batch_id: str
    batch_seq: int = 0
    ordinal: int = 0
    is_correction: bool = False
    label: str | None = None
    note: str | None = None

    @property
    def order_key(self) -> tuple[int, int, str]:
        return (self.batch_seq, self.ordinal, self.ballot_id)


@dataclass(frozen=True)
class RejectedBallot:
    ballot_id: str
    person_id: str
    batch_id: str
    reason: str
    raw_value: Any = None


@dataclass
class PersonResolution:
    person_id: str
    frame_region: str | None
    weight: float
    in_frame: bool
    effective_region: str | None
    status: str
    value: float | None = None
    adopted_ballot: Ballot | None = None
    legal_ballots: list[Ballot] = field(default_factory=list)
    rejected: list[RejectedBallot] = field(default_factory=list)
    conflict_regions: list[str] = field(default_factory=list)
    conflict_key: str | None = None
    moved_from_region: str | None = None
    explanation_zh: str | None = None

    def adopted_evidence(self) -> dict[str, Any] | None:
        if self.adopted_ballot is None:
            return None
        return ballot_evidence(self.adopted_ballot)


def ballot_evidence(ballot: Ballot) -> dict[str, Any]:
    return {
        "ballot_id": ballot.ballot_id,
        "person_id": ballot.person_id,
        "region_id": ballot.region_id,
        "value": normalize_number(ballot.value),
        "batch_id": ballot.batch_id,
        "batch_label": ballot.label,
        "batch_seq": ballot.batch_seq,
        "is_correction": bool(ballot.is_correction),
        "note": ballot.note,
    }


def _latest_frame(person_id: str, rows: list[FrameRow]) -> FrameRow | None:
    person_rows = [row for row in rows if row.person_id == person_id]
    if not person_rows:
        return None
    return max(person_rows, key=lambda row: (row.batch_seq, row.batch_id, row.ordinal))


def _conflict_explanation(person_id: str, ballots: list[Ballot]) -> str:
    claims = "；".join(
        f"{ballot.region_id} 收到有效值 {_format_number(ballot.value)}"
        f"（票 {ballot.ballot_id}，批次 {ballot.batch_id}）"
        for ballot in sorted(ballots, key=lambda item: item.order_key)
    )
    regions = "、".join(sorted({ballot.region_id for ballot in ballots}))
    return (
        f"受访者 {person_id} 在本签发版中同时存在无法相容的有效签票：{claims}。"
        f"这些签票分属 {regions}，全批只能采用一个相容值及归属，"
        f"但现有真票不支持唯一选择，因此 {regions} 各端均不能给出确定 P50/P95。"
    )


def _move_explanation(person_id: str, old_region: str | None, ballot: Ballot) -> str:
    old = old_region or "原调查框归属"
    return (
        f"补报更正：受访者 {person_id} 的归属由 {old} 更正为 {ballot.region_id}"
        f"（更正票 {ballot.ballot_id}，批次 {ballot.batch_id}，"
        f"本期观测值 {_format_number(ballot.value)}）。"
        f"新签发版中原地区 {old} 的分母退下，{ballot.region_id} 仅计一次。"
    )


def _format_number(value: float) -> str:
    if float(value).is_integer():
        return str(int(value))
    return f"{value:g}"


def resolve_person(
    person_id: str,
    frame_rows: list[FrameRow],
    ballots: list[Ballot],
) -> PersonResolution:
    """Resolve one person to a single adopted pair, or mark a conflict/missing."""
    frame = _latest_frame(person_id, frame_rows)
    frame_region = frame.region_id if frame is not None else None
    weight = coerce_weight(frame.weight) if frame is not None else 0.0

    legal: list[Ballot] = []
    rejected: list[RejectedBallot] = []
    for ballot in ballots:
        if LEGAL_VALUE_MIN <= float(ballot.value) <= LEGAL_VALUE_MAX:
            legal.append(ballot)
        else:
            rejected.append(
                RejectedBallot(
                    ballot_id=ballot.ballot_id,
                    person_id=person_id,
                    batch_id=ballot.batch_id,
                    reason=(
                        f"value {_format_number(ballot.value)} outside legal range "
                        f"[{_format_number(LEGAL_VALUE_MIN)}, {_format_number(LEGAL_VALUE_MAX)}]"
                    ),
                    raw_value=ballot.value,
                )
            )

    legal.sort(key=lambda ballot: ballot.order_key)

    if not legal:
        return PersonResolution(
            person_id=person_id,
            frame_region=frame_region,
            weight=weight,
            in_frame=frame is not None,
            effective_region=frame_region,
            status=STATUS_MISSING,
            rejected=rejected,
        )

    corrections = [ballot for ballot in legal if ballot.is_correction]
    if corrections:
        adopted = corrections[-1]
        moved_from = frame_region if frame_region != adopted.region_id else None
        explanation = (
            _move_explanation(person_id, frame_region, adopted) if moved_from else None
        )
        return PersonResolution(
            person_id=person_id,
            frame_region=frame_region,
            weight=weight,
            in_frame=frame is not None,
            effective_region=adopted.region_id,
            status=STATUS_CONFIRMED,
            value=float(adopted.value),
            adopted_ballot=adopted,
            legal_ballots=legal,
            rejected=rejected,
            moved_from_region=moved_from,
            explanation_zh=explanation,
        )

    distinct_pairs = {(ballot.region_id, float(ballot.value)) for ballot in legal}
    if len(distinct_pairs) == 1:
        adopted = legal[-1]
        return PersonResolution(
            person_id=person_id,
            frame_region=frame_region,
            weight=weight,
            in_frame=frame is not None,
            effective_region=adopted.region_id,
            status=STATUS_CONFIRMED,
            value=float(adopted.value),
            adopted_ballot=adopted,
            legal_ballots=legal,
            rejected=rejected,
        )

    conflict_regions = sorted({ballot.region_id for ballot in legal})
    conflict_key = f"conflict:{person_id}"
    return PersonResolution(
        person_id=person_id,
        frame_region=frame_region,
        weight=weight,
        in_frame=frame is not None,
        effective_region=frame_region,
        status=STATUS_CONFLICT,
        legal_ballots=legal,
        rejected=rejected,
        conflict_regions=conflict_regions,
        conflict_key=conflict_key,
        explanation_zh=_conflict_explanation(person_id, legal),
    )


def resolve_batch(
    frame_rows: list[FrameRow],
    ballots: list[Ballot],
) -> dict[str, PersonResolution]:
    """Resolve every person mentioned by the frame or by any ballot."""
    person_ids: set[str] = {row.person_id for row in frame_rows}
    person_ids.update(ballot.person_id for ballot in ballots)
    resolutions: dict[str, PersonResolution] = {}
    for person_id in sorted(person_ids):
        person_frame = [row for row in frame_rows if row.person_id == person_id]
        person_ballots = [ballot for ballot in ballots if ballot.person_id == person_id]
        resolutions[person_id] = resolve_person(person_id, person_frame, person_ballots)
    return resolutions


def _coverage(numerator: float, denominator: float) -> float | None:
    if denominator <= 0:
        return None
    return numerator / denominator


def build_region_report(
    region_id: str,
    resolutions: dict[str, PersonResolution],
    *,
    region_label: str | None = None,
) -> dict[str, Any]:
    """Build the published report for one region from resolved persons."""
    members = [
        resolution
        for resolution in resolutions.values()
        if resolution.effective_region == region_id
    ]
    members.sort(key=lambda item: item.person_id)

    frame_members = [member for member in members if member.in_frame]
    confirmed = [member for member in members if member.status == STATUS_CONFIRMED]
    missing = [member for member in members if member.status == STATUS_MISSING]

    conflict_members: list[PersonResolution] = []
    for resolution in resolutions.values():
        if resolution.status == STATUS_CONFLICT and region_id in resolution.conflict_regions:
            if resolution not in conflict_members:
                conflict_members.append(resolution)
    conflict_members.sort(key=lambda item: item.person_id)

    frame_count = len(frame_members)
    frame_weight = sum(member.weight for member in frame_members)
    confirmed_count = len(confirmed)
    covered_weight = sum(member.weight for member in confirmed)

    observations = [(member.value, member.weight) for member in confirmed if member.value is not None]
    quantiles = published_quantiles(observations)
    quantile_weight_total = sum(weight for _, weight in observations)

    missing_weights = [member.weight for member in missing]
    interval = quantile_interval_with_missing(observations, missing_weights)

    conflicts = [
        {
            "conflict_key": member.conflict_key,
            "person_id": member.person_id,
            "regions": member.conflict_regions,
            "frame_region_id": member.frame_region,
            "explanation_zh": member.explanation_zh,
            "ballots": [ballot_evidence(ballot) for ballot in member.legal_ballots],
        }
        for member in conflict_members
    ]

    rejected_ballots = [
        rejection
        for member in members
        for rejection in member.rejected
    ]
    rejected_ballots.extend(
        rejection
        for member in conflict_members
        for rejection in member.rejected
        if rejection not in rejected_ballots
    )

    if conflict_members:
        quantile_status = QUANTILE_CONFLICT
        p50: float | int | None = None
        p95: float | int | None = None
    elif not confirmed:
        quantile_status = QUANTILE_EMPTY
        p50 = None
        p95 = None
    else:
        quantile_status = QUANTILE_OK
        p50 = _round_number(quantiles["p50"])
        p95 = _round_number(quantiles["p95"])

    confirmed_observations = [
        {
            "person_id": member.person_id,
            "value": _round_number(member.value) if member.value is not None else None,
            "weight": _round_number(member.weight),
            "ballot_id": member.adopted_ballot.ballot_id if member.adopted_ballot else None,
        }
        for member in confirmed
    ]

    return {
        "region_id": region_id,
        "region_label": region_label or region_id,
        "frame_count": frame_count,
        "frame_weight": _round_number(frame_weight),
        "confirmed_count": confirmed_count,
        "covered_weight": _round_number(covered_weight),
        "missing_count": len(missing),
        "missing_weight": _round_number(sum(missing_weights)),
        "conflict_count": len(conflict_members),
        "rejected_ballot_count": len(rejected_ballots),
        "headcount_coverage": _coverage(confirmed_count, frame_count),
        "weight_coverage": _coverage(covered_weight, frame_weight),
        "quantile_status": quantile_status,
        "quantile_method": "weighted_nearest_rank",
        "quantile_rank": "nearest",
        "value_domain": [LEGAL_VALUE_MIN, LEGAL_VALUE_MAX],
        "p50": p50,
        "p95": p95,
        "quantile_weight_total": _round_number(quantile_weight_total),
        "quantile_interval": {
            "p50": [_round_number(bound) if bound is not None else None for bound in interval["p50"]],
            "p95": [_round_number(bound) if bound is not None else None for bound in interval["p95"]],
            "assumption": (
                "missing report values are unknown; lower bound places them at 0 "
                "and upper bound at 100 using their official weights"
            ),
            "assumption_zh": (
                "缺报者无确定观测值；区间下界把其权重置于合法范围 0，上界置于 100"
            ),
        },
        "conflicts": conflicts,
        "rejected_ballots": [
            {
                "ballot_id": item.ballot_id,
                "person_id": item.person_id,
                "batch_id": item.batch_id,
                "reason": item.reason,
                "raw_value": item.raw_value,
            }
            for item in rejected_ballots
        ],
        "confirmed_observations": confirmed_observations,
    }


def _round_number(value: float, digits: int = 9) -> float | int:
    """Round away binary float dust while keeping exact integer weights intact."""
    return normalize_number(value, digits)  # type: ignore[return-value]


def build_release_computation(
    frame_rows: list[FrameRow],
    ballots: list[Ballot],
    *,
    region_labels: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Resolve the whole batch and build every region report plus audit lists."""
    resolutions = resolve_batch(frame_rows, ballots)

    region_ids: set[str] = {row.region_id for row in frame_rows}
    region_ids.update(ballot.region_id for ballot in ballots)
    for resolution in resolutions.values():
        if resolution.effective_region:
            region_ids.add(resolution.effective_region)
        region_ids.update(resolution.conflict_regions)
    region_labels = region_labels or {}

    regions: dict[str, dict[str, Any]] = {}
    for region_id in sorted(region_ids):
        regions[region_id] = build_region_report(
            region_id, resolutions, region_label=region_labels.get(region_id)
        )

    conflicts: list[dict[str, Any]] = []
    moves: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for person_id in sorted(resolutions):
        resolution = resolutions[person_id]
        if resolution.status == STATUS_CONFLICT:
            conflicts.append(
                {
                    "conflict_key": resolution.conflict_key,
                    "person_id": person_id,
                    "regions": resolution.conflict_regions,
                    "frame_region_id": resolution.frame_region,
                    "explanation_zh": resolution.explanation_zh,
                    "ballots": [
                        ballot_evidence(ballot) for ballot in resolution.legal_ballots
                    ],
                }
            )
        if resolution.moved_from_region and resolution.adopted_ballot is not None:
            moves.append(
                {
                    "person_id": person_id,
                    "from_region_id": resolution.moved_from_region,
                    "to_region_id": resolution.effective_region,
                    "value": normalize_number(resolution.value) if resolution.value is not None else None,
                    "ballot": ballot_evidence(resolution.adopted_ballot),
                    "explanation_zh": resolution.explanation_zh,
                }
            )
        for rejection in resolution.rejected:
            rejected.append(
                {
                    "ballot_id": rejection.ballot_id,
                    "person_id": person_id,
                    "batch_id": rejection.batch_id,
                    "reason": rejection.reason,
                    "raw_value": rejection.raw_value,
                }
            )

    frame_person_count = sum(1 for item in resolutions.values() if item.in_frame)
    total_frame_weight = _round_number(
        sum(item.weight for item in resolutions.values() if item.in_frame)
    )
    confirmed_resolutions = [
        item for item in resolutions.values() if item.status == STATUS_CONFIRMED
    ]
    conflict_person_count = sum(
        1 for item in resolutions.values() if item.status == STATUS_CONFLICT
    )
    missing_person_count = sum(
        1 for item in resolutions.values() if item.status == STATUS_MISSING
    )

    period_observations = [
        (item.value, item.weight)
        for item in confirmed_resolutions
        if item.value is not None
    ]
    period_quantiles = published_quantiles(period_observations)
    period_missing_weights = [
        item.weight
        for item in resolutions.values()
        if item.status == STATUS_MISSING and item.in_frame
    ]
    period_interval = quantile_interval_with_missing(
        period_observations, period_missing_weights
    )
    period_quantile = {
        "quantile_status": QUANTILE_OK if period_observations else QUANTILE_EMPTY,
        "quantile_method": "weighted_nearest_rank",
        "p50": _round_number(period_quantiles["p50"]) if period_quantiles["p50"] is not None else None,
        "p95": _round_number(period_quantiles["p95"]) if period_quantiles["p95"] is not None else None,
        "quantile_interval": {
            "p50": [
                _round_number(bound) if bound is not None else None
                for bound in period_interval["p50"]
            ],
            "p95": [
                _round_number(bound) if bound is not None else None
                for bound in period_interval["p95"]
            ],
        },
    }

    return {
        "resolutions": resolutions,
        "regions": regions,
        "region_order": sorted(region_ids),
        "conflicts": conflicts,
        "moves": moves,
        "rejected_ballots": rejected,
        "period_quantile": period_quantile,
        "totals": {
            "frame_person_count": frame_person_count,
            "frame_weight": total_frame_weight,
            "confirmed_person_count": len(confirmed_resolutions),
            "missing_person_count": missing_person_count,
            "conflict_person_count": conflict_person_count,
            "region_count": len(region_ids),
        },
        "contract": {
            "headcount_coverage": "confirmed adopted persons / survey frame persons",
            "weight_coverage": (
                "sum of official weights of confirmed adopted persons / "
                "sum of official frame weights"
            ),
            "quantile": "weighted nearest-rank over confirmed observations",
            "value_domain": [LEGAL_VALUE_MIN, LEGAL_VALUE_MAX],
            "missing_interval": (
                "bounds from placing missing values at 0 and 100; "
                "missing weights affect the rank targets"
            ),
            "conflict_policy": (
                "one compatible (region, value) pair per person per issuance; "
                "unresolved conflicts withhold definite quantiles at every end"
            ),
        },
    }
