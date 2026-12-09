"""Exact paired randomization inference for ticket-clustered assignments.

Semantics (fixed by the task specification):

* The statistic is the equal-weight mean, over participating (complete) pairs,
  of the two stores' pass-rate difference under the ORIGINAL random grouping.
  Each pair contributes exactly one vote regardless of its observation count.
* The randomization unit is the lottery ticket. All pairs registered on one
  ticket flip orientation together inside every legally feasible allocation.
* The two-sided p-value is the original-chance-weighted fraction of feasible
  allocations whose absolute pair-difference statistic is at least the observed
  absolute statistic (equality is included).
* A version cutoff (``pilot_versions.as_of``) gates signed store-window
  results, so an old approved version reproduces its original sample while a
  late signed result only changes the window it belongs to.
* Actual (crossed-over) execution is computed and reported separately and never
  feeds the ticket randomization probability.
"""

from __future__ import annotations

import datetime as _dt
import json
import math
import os
from dataclasses import dataclass, field
from itertools import product
from typing import Any, Optional

from .schema import (
    REASON_ASSIGNMENT_INVALID,
    REASON_LABELS_ZH,
    REASON_OBSERVATIONS_EMPTY,
    REASON_STORE_RESULT_LATE,
    REASON_STORE_RESULT_MISSING,
    REASON_STORE_RESULT_PENDING,
)
from .storage import connect_pilot_db, persist_analysis, utc_now_iso

FLOAT_TOL = 1e-12
DISTRIBUTION_DETAIL_LIMIT = 4096


class AnalysisError(ValueError):
    """Raised when the pilot database or requested scope is not analysable."""


def _parse_ts(value: Optional[str]) -> Optional[_dt.datetime]:
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = _dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.replace(tzinfo=None)
    return parsed


def _round(value: Optional[float], digits: int = 10) -> Optional[float]:
    if value is None or (isinstance(value, float) and (math.isnan(value) or math.isinf(value))):
        return None
    return round(float(value), digits)


@dataclass
class Choice:
    """One legal allocation choice for one ticket."""

    allocation_id: str
    probability: float
    contributions: dict[str, float] = field(default_factory=dict)
    is_observed: bool = False


@dataclass
class EnumerationResult:
    statistic: float
    p_value_two_sided: float
    allocation_count: int
    extreme_allocation_count: int
    extreme_weight: float
    total_weight: float
    weighted: bool
    observed_allocation_ids: list[str]
    observed_statistic: float
    distribution: list[dict[str, Any]]


def enumerate_space(
    choice_groups: list[list[Choice]],
    pair_count: int,
    observed_statistic: float,
    *,
    observed_choice_ids: Optional[list[str]] = None,
    detail_limit: int = DISTRIBUTION_DETAIL_LIMIT,
) -> EnumerationResult:
    """Enumerate the Cartesian product of per-ticket legal choices.

    Each leaf statistic is ``sum(choice.contributions.values()) / pair_count``;
    choices inside a group (a ticket) are mutually exclusive and every pair on
    the ticket moves jointly because its contribution is carried by the same
    chosen allocation.
    """
    normalized_groups: list[list[Choice]] = []
    weighted = False
    for group in choice_groups:
        weights = [max(0.0, float(choice.probability)) for choice in group]
        weight_sum = sum(weights)
        if weight_sum > 0 and any(abs(w - 1.0 / len(group)) > 1e-12 for w in weights):
            weighted = True
            group = [
                Choice(
                    allocation_id=choice.allocation_id,
                    probability=w / weight_sum,
                    contributions=dict(choice.contributions),
                    is_observed=choice.is_observed,
                )
                for choice, w in zip(group, weights)
            ]
        normalized_groups.append(group)

    threshold = abs(observed_statistic) - FLOAT_TOL
    total_weight = 0.0
    extreme_weight = 0.0
    allocation_count = 0
    extreme_count = 0
    observed_ids = list(observed_choice_ids or [])
    observed_at_leaf: Optional[float] = None
    distribution: list[dict[str, Any]] = []
    include_detail = True

    for combo in product(*normalized_groups):
        numerator = 0.0
        weight = 1.0
        ids: list[str] = []
        for choice in combo:
            numerator += sum(choice.contributions.values())
            weight *= choice.probability
            ids.append(choice.allocation_id)
        statistic = numerator / pair_count if pair_count else 0.0
        total_weight += weight
        allocation_count += 1
        is_extreme = abs(statistic) >= threshold
        if is_extreme:
            extreme_count += 1
            extreme_weight += weight
        if observed_ids and ids == observed_ids:
            observed_at_leaf = statistic
        if include_detail and len(distribution) < detail_limit:
            distribution.append(
                {
                    "allocations": ids,
                    "statistic": _round(statistic),
                    "abs_statistic": _round(abs(statistic)),
                    "weight": _round(weight, 12),
                    "extreme": bool(is_extreme),
                }
            )
        elif len(distribution) == detail_limit:
            include_detail = False

    p_value = (extreme_weight / total_weight) if total_weight > 0 else 0.0
    if observed_at_leaf is not None and abs(observed_at_leaf - observed_statistic) > 1e-8:
        # The registered drawn allocation must reproduce the observed statistic.
        raise AnalysisError(
            "登记的已抽签分配无法复现实测配对差值："
            f"leaf={observed_at_leaf!r} observed={observed_statistic!r}"
        )

    return EnumerationResult(
        statistic=observed_statistic,
        p_value_two_sided=p_value,
        allocation_count=allocation_count,
        extreme_allocation_count=extreme_count,
        extreme_weight=extreme_weight,
        total_weight=total_weight,
        weighted=weighted,
        observed_allocation_ids=observed_ids,
        observed_statistic=observed_statistic,
        distribution=distribution,
    )


def build_allocation_space(
    included_pairs: list[dict[str, Any]],
    allocations_by_ticket: dict[str, list[dict]],
    rates: dict[str, dict],
) -> tuple[list[list[Choice]], list[str]]:
    """Build the per-ticket legal-choice groups for the included pairs.

    Each ticket becomes one group of mutually exclusive ``Choice`` objects; a
    choice carries the oriented pass-rate contribution of every included pair
    on that ticket, so pairs sharing a ticket flip jointly.
    """
    scoped_ticket_ids = sorted({pair["ticket_id"] for pair in included_pairs})
    choice_groups: list[list[Choice]] = []
    observed_choice_ids: list[str] = []
    for ticket_id in scoped_ticket_ids:
        ticket_allocs = allocations_by_ticket.get(ticket_id, [])
        if not ticket_allocs:
            raise AnalysisError(f"抽签票 {ticket_id} 缺少合法分配登记")
        choices: list[Choice] = []
        for allocation in ticket_allocs:
            contributions: dict[str, float] = {}
            for pair in included_pairs:
                if pair["ticket_id"] != ticket_id:
                    continue
                slot = allocation["assignment"].get(pair["pair_id"])
                slot_store = {record["slot"]: record["store_id"] for record in pair["stores"]}
                if slot == "A":
                    t_store, c_store = slot_store["A"], slot_store["B"]
                elif slot == "B":
                    t_store, c_store = slot_store["B"], slot_store["A"]
                else:
                    raise AnalysisError(
                        f"分配 {allocation['allocation_id']} 未定义配对 {pair['pair_id']} 的方向"
                    )
                t_rate = rates[t_store]["pass_rate"]
                c_rate = rates[c_store]["pass_rate"]
                contributions[pair["pair_id"]] = t_rate - c_rate
            choices.append(
                Choice(
                    allocation_id=allocation["allocation_id"],
                    probability=float(allocation["probability"]),
                    contributions=contributions,
                    is_observed=bool(allocation["is_observed"]),
                )
            )
            if allocation.get("is_observed"):
                observed_choice_ids.append(allocation["allocation_id"])
        choice_groups.append(choices)
    return choice_groups, observed_choice_ids


def _load_rows(conn, sql: str, params: tuple = ()) -> list[dict]:
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def load_analysis(
    db_path: str | os.PathLike[str],
    window_id: Optional[str] = None,
    version_id: Optional[str] = None,
) -> dict[str, Any]:
    """Load and evaluate one version/window slice from a pilot database."""
    conn = connect_pilot_db(db_path, readonly=True)
    try:
        versions = _load_rows(
            conn, "SELECT * FROM pilot_versions ORDER BY approved_at, version_id"
        )
        if not versions:
            raise AnalysisError("试点库中没有 pilot_versions 版本登记")
        if version_id:
            version = next((v for v in versions if v["version_id"] == version_id), None)
            if version is None:
                raise AnalysisError(f"找不到试验版本：{version_id}")
        else:
            current = [v for v in versions if v.get("is_current")]
            version = (current or versions)[-1]

        windows = _load_rows(
            conn, "SELECT * FROM pilot_windows ORDER BY ends_at, window_id"
        )
        if not windows:
            raise AnalysisError("试点库中没有 pilot_windows 观察窗登记")
        if window_id:
            window = next((w for w in windows if w["window_id"] == window_id), None)
            if window is None:
                raise AnalysisError(f"找不到观察窗：{window_id}")
        else:
            window = windows[-1]

        cutoff = _parse_ts(version.get("as_of") or version.get("approved_at"))

        stores = {
            row["store_id"]: row
            for row in _load_rows(conn, "SELECT * FROM pilot_stores")
        }
        pairs = _load_rows(
            conn,
            """
            SELECT p.*, d.name AS district_name, t.note AS ticket_note,
                   t.unit_kind AS ticket_unit_kind, t.drawn_at AS ticket_drawn_at
            FROM pilot_pairs p
            JOIN pilot_districts d ON d.district_id = p.district_id
            LEFT JOIN pilot_tickets t ON t.ticket_id = p.ticket_id
            ORDER BY p.pair_id
            """,
        )
        signoffs = {
            row["store_id"]: row
            for row in _load_rows(
                conn,
                "SELECT * FROM pilot_signoffs WHERE window_id = ?",
                (window["window_id"],),
            )
        }
        rate_rows = _load_rows(
            conn,
            """
            SELECT store_id, COUNT(*) AS n_obs, COALESCE(SUM(passed), 0) AS n_passed
            FROM pilot_observations WHERE window_id = ? GROUP BY store_id
            """,
            (window["window_id"],),
        )
        rates = {
            row["store_id"]: {
                "n_obs": int(row["n_obs"]),
                "n_passed": int(row["n_passed"]),
                "pass_rate": (
                    int(row["n_passed"]) / int(row["n_obs"])
                    if int(row["n_obs"])
                    else None
                ),
            }
            for row in rate_rows
        }
        allocations = _load_rows(
            conn,
            """
            SELECT * FROM pilot_ticket_allocations
            ORDER BY ticket_id, alloc_index, allocation_id
            """,
        )
        allocations_by_ticket: dict[str, list[dict]] = {}
        for allocation in allocations:
            allocation["assignment"] = json.loads(allocation["assignment_json"])
            allocations_by_ticket.setdefault(allocation["ticket_id"], []).append(
                allocation
            )

        assignment_rows = _load_rows(
            conn,
            "SELECT * FROM pilot_original_assignments WHERE version_id = ?",
            (version["version_id"],),
        )
        original_arms: dict[tuple[str, str], str] = {
            (row["pair_id"], row["store_id"]): row["arm"] for row in assignment_rows
        }
        observed_alloc_by_ticket: dict[str, dict] = {}
        for ticket_id, allocs in allocations_by_ticket.items():
            observed = [a for a in allocs if a.get("is_observed")]
            if observed:
                observed_alloc_by_ticket[ticket_id] = observed[0]

        actual_rows = _load_rows(
            conn,
            "SELECT * FROM pilot_actual_assignments WHERE window_id = ?",
            (window["window_id"],),
        )
        actual_arms: dict[tuple[str, str], dict] = {
            (row["pair_id"], row["store_id"]): row for row in actual_rows
        }

        pair_records: list[dict[str, Any]] = []
        included_pairs: list[dict[str, Any]] = []

        for pair in pairs:
            pair_id = pair["pair_id"]
            member_slots = (
                ("A", pair["side_a_store"]),
                ("B", pair["side_b_store"]),
            )
            store_records = []
            exclusion: Optional[dict[str, str]] = None

            for slot, store_id in member_slots:
                store = stores.get(store_id, {"store_id": store_id, "name": store_id, "district_id": pair["district_id"]})
                signoff = signoffs.get(store_id)
                stats = rates.get(store_id, {"n_obs": 0, "n_passed": 0, "pass_rate": None})
                signed_at = signoff["signed_at"] if signoff else None
                signer = signoff["signer"] if signoff else None
                state = signoff["state"] if signoff else None

                visible = False
                reason_code = None
                if signoff is None:
                    reason_code = REASON_STORE_RESULT_MISSING
                elif state != "signed":
                    reason_code = REASON_STORE_RESULT_PENDING
                else:
                    signed_dt = _parse_ts(signed_at)
                    if cutoff is not None and signed_dt is not None and signed_dt > cutoff:
                        reason_code = REASON_STORE_RESULT_LATE
                    elif stats["n_obs"] <= 0:
                        reason_code = REASON_OBSERVATIONS_EMPTY
                    else:
                        visible = True
                if reason_code is not None and exclusion is None:
                    reason_text = REASON_LABELS_ZH.get(reason_code, reason_code)
                    if reason_code == REASON_STORE_RESULT_LATE:
                        reason_text = (
                            f"门店 {store_id}（{store.get('name', store_id)}）的结果于 "
                            f"{signed_at} 签署，晚于本版本批准截止 {version['as_of']}，"
                            "因此该配对在本版本中不参与比较"
                        )
                    elif reason_code == REASON_STORE_RESULT_PENDING:
                        reason_text = (
                            f"门店 {store_id}（{store.get('name', store_id)}）在观察窗 "
                            f"{window['window_id']} 的结果尚未签署，配对不齐备"
                        )
                    elif reason_code == REASON_STORE_RESULT_MISSING:
                        reason_text = (
                            f"门店 {store_id}（{store.get('name', store_id)}）在观察窗 "
                            f"{window['window_id']} 没有签署结果登记，配对不齐备"
                        )
                    elif reason_code == REASON_OBSERVATIONS_EMPTY:
                        reason_text = (
                            f"门店 {store_id}（{store.get('name', store_id)}）在观察窗 "
                            f"{window['window_id']} 没有有效观测行，无法计算通过率"
                        )
                    exclusion = {
                        "code": reason_code,
                        "reason": reason_text,
                        "store_id": store_id,
                        "store_name": store.get("name", store_id),
                        "signed_at": signed_at,
                        "cutoff": version["as_of"],
                    }

                arm = original_arms.get((pair_id, store_id))
                actual = actual_arms.get((pair_id, store_id))
                store_records.append(
                    {
                        "slot": slot,
                        "store_id": store_id,
                        "name": store.get("name", store_id),
                        "district_id": store.get("district_id", pair["district_id"]),
                        "original_arm": arm,
                        "actual_arm": actual["actual_arm"] if actual else None,
                        "crossed_over": bool(actual["crossed_over"]) if actual else False,
                        "n_obs": stats["n_obs"],
                        "n_passed": stats["n_passed"],
                        "pass_rate": _round(stats["pass_rate"], 6),
                        "signed_at": signed_at,
                        "signer": signer,
                        "signoff_state": state,
                        "result_visible_in_version": visible,
                    }
                )

            # Resolve the original treatment/control stores for this pair.
            original = None
            arm_map = {record["store_id"]: record["original_arm"] for record in store_records}
            treatment_id = next((sid for sid, arm in arm_map.items() if arm == "treatment"), None)
            control_id = next((sid for sid, arm in arm_map.items() if arm == "control"), None)

            if treatment_id is None or control_id is None or treatment_id == control_id:
                # Fall back to the registered drawn allocation (design snapshot).
                observed_alloc = observed_alloc_by_ticket.get(pair["ticket_id"])
                if observed_alloc is not None:
                    slot = observed_alloc["assignment"].get(pair_id)
                    if slot == "A":
                        treatment_id, control_id = pair["side_a_store"], pair["side_b_store"]
                    elif slot == "B":
                        treatment_id, control_id = pair["side_b_store"], pair["side_a_store"]
                    for record in store_records:
                        if record["store_id"] == treatment_id:
                            record["original_arm"] = "treatment"
                        elif record["store_id"] == control_id:
                            record["original_arm"] = "control"
                if treatment_id is None or control_id is None:
                    if exclusion is None:
                        exclusion = {
                            "code": REASON_ASSIGNMENT_INVALID,
                            "reason": REASON_LABELS_ZH[REASON_ASSIGNMENT_INVALID],
                            "store_id": None,
                            "store_name": None,
                            "signed_at": None,
                            "cutoff": version["as_of"],
                        }

            included = exclusion is None and treatment_id is not None and control_id is not None
            if included:
                t_rate = rates[treatment_id]["pass_rate"]
                c_rate = rates[control_id]["pass_rate"]
                pair_diff = t_rate - c_rate
                original = {
                    "treatment_store_id": treatment_id,
                    "control_store_id": control_id,
                    "treatment_pass_rate": _round(t_rate, 6),
                    "control_pass_rate": _round(c_rate, 6),
                    "pair_diff": _round(pair_diff, 10),
                }

            # Actual-execution orientation (reported separately). It follows the
            # same version/window sample so reopening an old approved version
            # never sees a result that only arrived in a later version.
            actual_block = None
            if included:
                actual_treatment = next(
                    (r["store_id"] for r in store_records if r["actual_arm"] == "treatment"),
                    None,
                )
                actual_control = next(
                    (r["store_id"] for r in store_records if r["actual_arm"] == "control"),
                    None,
                )
                if actual_treatment and actual_control and actual_treatment != actual_control:
                    at_rate = rates.get(actual_treatment, {}).get("pass_rate")
                    ac_rate = rates.get(actual_control, {}).get("pass_rate")
                    if at_rate is not None and ac_rate is not None:
                        actual_block = {
                            "treatment_store_id": actual_treatment,
                            "control_store_id": actual_control,
                            "treatment_pass_rate": _round(at_rate, 6),
                            "control_pass_rate": _round(ac_rate, 6),
                            "pair_diff": _round(at_rate - ac_rate, 10),
                        }

            record = {
                "pair_id": pair_id,
                "label": pair.get("label"),
                "district_id": pair["district_id"],
                "district_name": pair.get("district_name"),
                "ticket_id": pair["ticket_id"],
                "ticket_note": pair.get("ticket_note"),
                "stores": store_records,
                "included": included,
                "exclusion": exclusion,
                "original": original,
                "actual": actual_block,
            }
            pair_records.append(record)
            if included:
                included_pairs.append(record)

        if not included_pairs:
            raise AnalysisError(
                f"版本 {version['version_id']} 观察窗 {window['window_id']} 没有任何齐备配对，"
                "无法计算随机化概率"
            )

        k = len(included_pairs)
        observed_statistic = sum(p["original"]["pair_diff"] for p in included_pairs) / k

        # Build the ticket-cluster feasible allocation space.
        scoped_ticket_ids = sorted({p["ticket_id"] for p in included_pairs})
        choice_groups, observed_choice_ids = build_allocation_space(
            included_pairs, allocations_by_ticket, rates
        )

        randomization = enumerate_space(
            choice_groups,
            k,
            observed_statistic,
            observed_choice_ids=observed_choice_ids,
        )

        # Legacy (incorrect) analysis: treat every pair as an independent draw.
        independent_groups: list[list[Choice]] = []
        independent_observed_ids: list[str] = []
        for pair in included_pairs:
            delta = pair["original"]["pair_diff"]
            observed_alloc_id = f"independent:{pair['pair_id']}:observed"
            mirror_alloc_id = f"independent:{pair['pair_id']}:flip"
            independent_groups.append(
                [
                    Choice(
                        allocation_id=observed_alloc_id,
                        probability=0.5,
                        contributions={pair["pair_id"]: delta},
                        is_observed=True,
                    ),
                    Choice(
                        allocation_id=mirror_alloc_id,
                        probability=0.5,
                        contributions={pair["pair_id"]: -delta},
                    ),
                ]
            )
            independent_observed_ids.append(observed_alloc_id)
        legacy = enumerate_space(
            independent_groups,
            k,
            observed_statistic,
            observed_choice_ids=independent_observed_ids,
            detail_limit=1,
        )

        # Actual-execution summary (separate listing, no ticket p-value).
        actual_valid = [p for p in pair_records if p["actual"] is not None]
        actual_mean = (
            sum(p["actual"]["pair_diff"] for p in actual_valid) / len(actual_valid)
            if actual_valid
            else None
        )
        crossovers = []
        for pair in pair_records:
            if not pair["included"]:
                continue
            for store in pair["stores"]:
                if store["crossed_over"] and store["original_arm"] and store["actual_arm"]:
                    if store["original_arm"] != store["actual_arm"]:
                        crossovers.append(
                            {
                                "pair_id": pair["pair_id"],
                                "district_id": pair["district_id"],
                                "district_name": pair["district_name"],
                                "store_id": store["store_id"],
                                "store_name": store["name"],
                                "original_arm": store["original_arm"],
                                "actual_arm": store["actual_arm"],
                            }
                        )

        ticket_registry = []
        for ticket_id in scoped_ticket_ids:
            ticket_row = next(
                (p for p in pairs if p["ticket_id"] == ticket_id), None
            )
            ticket_registry.append(
                {
                    "ticket_id": ticket_id,
                    "district_id": ticket_row["district_id"] if ticket_row else None,
                    "district_name": ticket_row["district_name"] if ticket_row else None,
                    "drawn_at": ticket_row["ticket_drawn_at"] if ticket_row else None,
                    "unit_kind": ticket_row["ticket_unit_kind"] if ticket_row else None,
                    "allocations": [
                        {
                            "allocation_id": a["allocation_id"],
                            "alloc_index": a["alloc_index"],
                            "original_chance": a["probability"],
                            "assignment": a["assignment"],
                            "is_observed": bool(a["is_observed"]),
                        }
                        for a in allocations_by_ticket[ticket_id]
                    ],
                }
            )

        result = {
            "ok": True,
            "kind": "store_pilot_main_result",
            "generated_at": utc_now_iso(),
            "database_path": os.path.abspath(os.fspath(db_path)),
            "window": window,
            "version": version,
            "scope": {
                "district_ids": sorted({p["district_id"] for p in pair_records}),
                "ticket_ids": scoped_ticket_ids,
            },
            "counts": {
                "pairs_total": len(pair_records),
                "pairs_participating": k,
                "pairs_excluded": len(pair_records) - k,
                "tickets_in_scope": len(scoped_ticket_ids),
            },
            "pairs": pair_records,
            "participating_pair_ids": [p["pair_id"] for p in included_pairs],
            "excluded_pairs": [
                {
                    "pair_id": p["pair_id"],
                    "district_id": p["district_id"],
                    "district_name": p["district_name"],
                    "ticket_id": p["ticket_id"],
                    "exclusion": p["exclusion"],
                }
                for p in pair_records
                if not p["included"]
            ],
            "original_analysis": {
                "grouping": "original_random_assignment",
                "weighting": "equal_weight_per_pair",
                "statistic_name": "equal_weight_mean_pair_pass_rate_difference",
                "observed_statistic": _round(observed_statistic),
                "pair_differences": [
                    {
                        "pair_id": p["pair_id"],
                        "ticket_id": p["ticket_id"],
                        "district_name": p["district_name"],
                        "pair_diff": p["original"]["pair_diff"],
                        "treatment_store_id": p["original"]["treatment_store_id"],
                        "control_store_id": p["original"]["control_store_id"],
                    }
                    for p in included_pairs
                ],
                "randomization": {
                    "method": "exact_two_sided_ticket_cluster_randomization",
                    "randomization_unit": "lottery_ticket",
                    "shared_ticket_pairs_flip_together": True,
                    "tail_rule": "abs(allocation_statistic) >= abs(observed_statistic)",
                    "include_equally_extreme": True,
                    "two_sided_p_value": _round(randomization.p_value_two_sided, 12),
                    "allocation_count": randomization.allocation_count,
                    "extreme_allocation_count": randomization.extreme_allocation_count,
                    "probability_weighted": randomization.weighted,
                    "observed_allocation_ids": randomization.observed_allocation_ids,
                    "distribution": randomization.distribution,
                },
                "legacy_independent_draw": {
                    "method": "naive_independent_pair_draw",
                    "two_sided_p_value": _round(legacy.p_value_two_sided, 12),
                    "allocation_count": legacy.allocation_count,
                    "extreme_allocation_count": legacy.extreme_allocation_count,
                    "warning": (
                        "错误地把共用一张抽签票的门店对当作独立抽签；"
                        "同票配对在合法分配中共同换向，该概率会报偏。"
                    ),
                },
            },
            "actual_execution": {
                "grouping": "actual_implementation_crossover",
                "reported_separately": True,
                "valid_pair_count": len(actual_valid),
                "mean_pair_diff": _round(actual_mean),
                "pairs": [
                    {
                        "pair_id": p["pair_id"],
                        "district_name": p["district_name"],
                        "ticket_id": p["ticket_id"],
                        "actual": p["actual"],
                        "included_in_original_sample": p["included"],
                    }
                    for p in pair_records
                ],
                "crossovers": crossovers,
                "note": (
                    "实际交叉实施按门店真实执行的组别另列，属于实施效果描述；"
                    "原抽签票的双侧随机化概率只针对原随机分组，不与本部分混用。"
                ),
            },
            "ticket_registry": ticket_registry,
            "versions": versions,
            "windows": windows,
            "method_notes": [
                "原分配下每对先算两组门店通过率之差，再对齐备配对取等权平均（每对一票，不按观测行数加权）。",
                "随机化空间按抽签票枚举：同一张票上的多对门店在每个可行分配中共同换向，概率取登记的原机会加权。",
                "双侧概率 = 满足 |T_alloc| >= |T_obs| 的可行分配（含与实测同样极端）的原机会占比。",
                "版本按批准截止时间截取已签署结果：旧批准版可原样重开；新版补齐的迟到签署结果只影响其所属观察窗。",
                "实际交叉实施结果单独列示，不参与原分组的抽签随机化检验。",
            ],
        }
        return result
    finally:
        conn.close()


def analyze_window(
    db_path: str | os.PathLike[str],
    window_id: Optional[str] = None,
    version_id: Optional[str] = None,
    *,
    persist: bool = False,
) -> dict[str, Any]:
    """Analyse one version/window slice; optionally persist the run."""
    result = load_analysis(db_path, window_id, version_id)
    if persist:
        conn = connect_pilot_db(db_path)
        try:
            persist_analysis(conn, result)
        finally:
            conn.close()
    return result


def list_versions(db_path: str | os.PathLike[str]) -> list[dict]:
    conn = connect_pilot_db(db_path, readonly=True)
    try:
        return _load_rows(conn, "SELECT * FROM pilot_versions ORDER BY approved_at")
    finally:
        conn.close()


def list_windows(db_path: str | os.PathLike[str]) -> list[dict]:
    conn = connect_pilot_db(db_path, readonly=True)
    try:
        return _load_rows(conn, "SELECT * FROM pilot_windows ORDER BY starts_at")
    finally:
        conn.close()


def ticket_registry(db_path: str | os.PathLike[str]) -> list[dict]:
    conn = connect_pilot_db(db_path, readonly=True)
    try:
        rows = _load_rows(
            conn,
            """
            SELECT t.ticket_id, t.district_id, d.name AS district_name,
                   t.drawn_at, t.unit_kind, a.allocation_id, a.alloc_index,
                   a.probability AS original_chance, a.assignment_json,
                   a.is_observed AS drawn_allocation
            FROM pilot_tickets t
            JOIN pilot_districts d ON d.district_id = t.district_id
            JOIN pilot_ticket_allocations a ON a.ticket_id = t.ticket_id
            ORDER BY t.ticket_id, a.alloc_index
            """,
        )
        for row in rows:
            row["assignment"] = json.loads(row.pop("assignment_json"))
            row["drawn_allocation"] = bool(row["drawn_allocation"])
        return rows
    finally:
        conn.close()
