"""Compute versioned compliance tables from re-parsed offline scrapes.

Certification rules implemented here
------------------------------------
* A histogram threshold count is **exact** only when an emitted bucket boundary
  aligns with the threshold after unit normalization (or when the bracketing
  cumulative counts happen to coincide).
* Otherwise the count is provably bounded by the two nearest emitted buckets:
  ``[count(le <= b_low), count(le <= b_high)]``. The report names the station
  and those buckets as the constraining evidence.
* Cumulative histograms only yield a window delta between two scrapes that share
  one process identity and whose bucket series stay monotonic. An identity
  change (process restart) or a counter reset between two captures is a
  breakpoint: the cross-break growth is never certified and contributes nothing
  to the two-station shared window.
* The joint table aggregates only time intervals that every participating
  station certifies on the same scrape boundary grid (the shared valid window).
  Single-station chains and raw snapshots remain available in the station detail.
* A late ``certified_profile`` archive (a richer bucket tier for an already
  archived segment) may promote one station's verdict to exact after consistency
  checks against the regular scrapes; the older issue stays frozen on its own
  pinned bundles.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from .scrapeio import BucketPoint, Snapshot, bundle_index_dict, load_bundles
from .util import (
    as_int_count,
    canonical_fingerprint,
    format_boundary,
    identity_iso,
    iso_utc,
    median,
)

EQUALITY_TOLERANCE = 1e-9


# ---------------------------------------------------------------------------
# Threshold evaluation
# ---------------------------------------------------------------------------


def bucket_ref(point: BucketPoint, station_cfg: dict[str, Any]) -> dict[str, Any]:
    factor = float(station_cfg["to_seconds"])
    unit_display = station_cfg.get("bucket_unit_display", station_cfg.get("bucket_unit", ""))
    return {
        "le_label": point.le_label,
        "le_value": point.le_value,
        "unit": station_cfg.get("bucket_unit"),
        "boundary_seconds": point.le_value * factor,
        "display": format_boundary(point.le_value, unit_display),
        "cumulative": as_int_count(point.cumulative),
    }


def evaluate_threshold(
    buckets: list[BucketPoint],
    total_count: int,
    threshold_seconds: float,
    station_cfg: dict[str, Any],
) -> dict[str, Any]:
    """Return an exact verdict or a provable integer interval for the threshold."""
    factor = float(station_cfg["to_seconds"])
    unit_display = station_cfg.get("bucket_unit_display", station_cfg.get("bucket_unit", ""))
    target_raw = threshold_seconds / factor
    finite = sorted(buckets, key=lambda point: point.le_value)

    aligned = None
    for point in finite:
        if abs(point.le_value - target_raw) <= EQUALITY_TOLERANCE * max(1.0, abs(target_raw)):
            aligned = point
            break

    target_ref = {
        "threshold_seconds": threshold_seconds,
        "target_in_bucket_unit": target_raw,
        "display": format_boundary(target_raw, unit_display),
    }

    if aligned is not None:
        exact = as_int_count(aligned.cumulative)
        return {
            "status": "exact",
            "exact": exact,
            "lower": exact,
            "upper": exact,
            "exact_reason": "aligned_certified_bucket",
            "target": target_ref,
            "exact_boundary": bucket_ref(aligned, station_cfg),
            "lower_bucket": bucket_ref(aligned, station_cfg),
            "upper_bucket": bucket_ref(aligned, station_cfg),
        }

    below = [point for point in finite if point.le_value < target_raw - EQUALITY_TOLERANCE]
    above = [point for point in finite if point.le_value > target_raw + EQUALITY_TOLERANCE]
    lower_point = max(below, key=lambda point: point.le_value) if below else None
    upper_point = min(above, key=lambda point: point.le_value) if above else None

    lower = as_int_count(lower_point.cumulative) if lower_point is not None else 0
    upper_candidates = [as_int_count(total_count)]
    if upper_point is not None:
        upper_candidates.append(as_int_count(upper_point.cumulative))
    upper = min(upper_candidates)

    verdict: dict[str, Any] = {
        "status": "interval",
        "exact": None,
        "lower": lower,
        "upper": upper,
        "exact_reason": None,
        "target": target_ref,
        "exact_boundary": None,
        "lower_bucket": bucket_ref(lower_point, station_cfg) if lower_point else None,
        "upper_bucket": bucket_ref(upper_point, station_cfg) if upper_point else None,
    }

    if lower == upper:
        verdict.update(
            status="exact",
            exact=lower,
            exact_reason="bracketing_counts_coincide",
            exact_boundary=verdict["lower_bucket"],
        )
    return verdict


def verdict_headline(verdict: dict[str, Any]) -> str:
    if verdict["status"] == "exact":
        return f"精确 {verdict['exact']} 件"
    return f"可证区间 {verdict['lower']}–{verdict['upper']} 件"


# ---------------------------------------------------------------------------
# Delta histograms between consecutive scrapes
# ---------------------------------------------------------------------------


def delta_between(prev: Snapshot, current: Snapshot) -> tuple[list[BucketPoint], int, list[str]]:
    prev_map = {point.le_value: point for point in prev.buckets}
    current_map = {point.le_value: point for point in current.buckets}
    warnings: list[str] = []
    if set(prev_map) != set(current_map):
        warnings.append("BUCKET_PROFILE_CHANGED")
        shared = sorted(set(prev_map) & set(current_map))
    else:
        shared = sorted(prev_map)

    delta_points: list[BucketPoint] = []
    for le_value in shared:
        prev_point = prev_map[le_value]
        current_point = current_map[le_value]
        delta_points.append(
            BucketPoint(
                le_label=prev_point.le_label,
                le_value=le_value,
                cumulative=current_point.cumulative - prev_point.cumulative,
            )
        )
    count_delta = as_int_count(current.count - prev.count)
    if current.count < prev.count - 0.5:
        warnings.append("COUNTER_RESET_OR_NON_MONOTONIC_COUNT")
    for point in delta_points:
        if point.cumulative < -1e-6:
            warnings.append("BUCKET_NOT_MONOTONIC")
            break
    return delta_points, count_delta, warnings


def aggregate_delta_views(
    views: list[tuple[list[BucketPoint], int]],
) -> tuple[list[BucketPoint], int]:
    if not views:
        return [], 0
    boundaries = [point.le_value for point in views[0][0]]
    labels = {point.le_value: point.le_label for point in views[0][0]}
    totals = {le: 0.0 for le in boundaries}
    total_count = 0
    for buckets, count_delta in views:
        total_count += count_delta
        counts = {point.le_value: point.cumulative for point in buckets}
        for le in boundaries:
            totals[le] += counts.get(le, 0.0)
    aggregated = [
        BucketPoint(le_label=labels[le], le_value=le, cumulative=totals[le])
        for le in boundaries
    ]
    return aggregated, total_count


def points_from_pair_dicts(pair: dict[str, Any]) -> list[BucketPoint]:
    return [
        BucketPoint(le_label=item["le_label"], le_value=float(item["le_value"]),
                    cumulative=float(item["cumulative"]))
        for item in pair.get("buckets_delta") or []
    ]


# ---------------------------------------------------------------------------
# Per-station period analysis
# ---------------------------------------------------------------------------


def snapshot_summary(snapshot: Snapshot) -> dict[str, Any]:
    return {
        "source_ref": snapshot.source_ref,
        "bundle_id": snapshot.bundle_id,
        "captured_at": iso_utc(snapshot.captured_at),
        "role": snapshot.role,
        "identity": identity_iso(snapshot.identity_epoch),
        "identity_epoch": snapshot.identity_epoch,
        "count": snapshot.count,
        "sum": round(snapshot.sum_value, 6),
        "buckets": [
            {"le_label": point.le_label, "le_value": point.le_value,
             "cumulative": as_int_count(point.cumulative)}
            for point in snapshot.buckets
        ],
    }


def analyze_station(
    station_id: str,
    station_cfg: dict[str, Any],
    period_cfg: dict[str, Any],
    snapshots: list[Snapshot],
    profiles: list[Snapshot],
    threshold_seconds: float,
) -> dict[str, Any]:
    snapshots = sorted(snapshots, key=lambda snap: snap.captured_at)
    times = [snap.captured_at for snap in snapshots]
    gaps = [(right - left).total_seconds() for left, right in zip(times, times[1:])]
    cadence = median(gaps) if gaps else 0.0

    pairs: list[dict[str, Any]] = []
    breaks: list[dict[str, Any]] = []
    missing_slots: list[dict[str, Any]] = []

    for index, (prev, current) in enumerate(zip(snapshots, snapshots[1:])):
        gap_seconds = (current.captured_at - prev.captured_at).total_seconds()
        missing_count = 0
        estimated_slots: list[str] = []
        if cadence > 0 and gap_seconds > 1.5 * cadence:
            missing_count = max(0, int(round(gap_seconds / cadence)) - 1)
            for slot_index in range(1, missing_count + 1):
                slot_time = prev.captured_at.fromtimestamp(
                    prev.captured_at.timestamp() + slot_index * cadence,
                    tz=prev.captured_at.tzinfo,
                )
                estimated_slots.append(iso_utc(slot_time))
                missing_slots.append(
                    {
                        "estimated_slot": iso_utc(slot_time),
                        "between": [iso_utc(prev.captured_at), iso_utc(current.captured_at)],
                        "evidence": "capture_gap_vs_median_cadence",
                    }
                )

        identity_same = (
            prev.identity_epoch is not None
            and current.identity_epoch is not None
            and abs(prev.identity_epoch - current.identity_epoch) < 1e-6
        )
        delta_points, count_delta, warnings = delta_between(prev, current)

        reasons: list[str] = []
        if not identity_same:
            reasons.append("IDENTITY_CHANGED")
        if missing_count > 0:
            reasons.append("MISSING_SCRAPE")
        reasons.extend(warnings)

        certified = not reasons
        pair_dict: dict[str, Any] = {
            "index": index,
            "start": iso_utc(prev.captured_at),
            "end": iso_utc(current.captured_at),
            "start_source_ref": prev.source_ref,
            "end_source_ref": current.source_ref,
            "gap_seconds": gap_seconds,
            "cadence_seconds": cadence,
            "missing_slots_estimated": missing_count,
            "estimated_missing_slots": estimated_slots,
            "identity_from": identity_iso(prev.identity_epoch),
            "identity_to": identity_iso(current.identity_epoch),
            "identity_changed": not identity_same,
            "reasons": reasons,
            "certified": certified,
            "count_delta": count_delta if certified else None,
            "buckets_delta": (
                [
                    {"le_label": point.le_label, "le_value": point.le_value,
                     "cumulative": as_int_count(point.cumulative)}
                    for point in delta_points
                ]
                if certified
                else None
            ),
        }
        pairs.append(pair_dict)

        if not certified:
            breaks.append(
                {
                    "station_id": station_id,
                    "interval": [pair_dict["start"], pair_dict["end"]],
                    "start_source_ref": prev.source_ref,
                    "end_source_ref": current.source_ref,
                    "identity_from": pair_dict["identity_from"],
                    "identity_to": pair_dict["identity_to"],
                    "identity_changed": pair_dict["identity_changed"],
                    "missing_slots": missing_count,
                    "estimated_missing_slots": estimated_slots,
                    "reasons": reasons,
                    "rule": "跨进程身份断点/缺抓/计数非单调的相邻抓取增长不予认证",
                }
            )

    certified_views = [
        (points_from_pair_dicts(pair), int(pair["count_delta"]))
        for pair in pairs
        if pair["certified"]
    ]
    aggregate_points, denominator = aggregate_delta_views(certified_views)
    bucket_verdict = evaluate_threshold(
        aggregate_points, denominator, threshold_seconds, station_cfg
    )

    certified_intervals = [
        [pair["start"], pair["end"]] for pair in pairs if pair["certified"]
    ]

    chains = _build_chains(pairs, snapshots, station_cfg, threshold_seconds)
    naive_diagnostic = _naive_head_tail(snapshots, threshold_seconds, station_cfg, bool(breaks))

    attestation = _build_attestation(
        profiles, aggregate_points, denominator, threshold_seconds, station_cfg
    )

    if attestation is not None and attestation["consistent"] and attestation["verdict"]["status"] == "exact":
        primary_verdict = attestation["verdict"]
        primary_evidence = "certified_profile"
        certified_exact = attestation["verdict"]["exact"]
    else:
        primary_verdict = bucket_verdict
        primary_evidence = "certified_pair_deltas"
        certified_exact = bucket_verdict["exact"] if bucket_verdict["status"] == "exact" else None

    return {
        "station_id": station_id,
        "display_name": station_cfg.get("display_name", station_id),
        "metric": station_cfg["metric"],
        "bucket_unit": station_cfg.get("bucket_unit"),
        "bucket_unit_display": station_cfg.get("bucket_unit_display", station_cfg.get("bucket_unit", "")),
        "note": station_cfg.get("note"),
        "denominator_certified": denominator,
        "certified_exact_compliant": certified_exact,
        "primary_evidence": primary_evidence,
        "primary_verdict": primary_verdict,
        "bucket_tier_verdict": bucket_verdict,
        "coverage": {
            "period_start": period_cfg["start"],
            "period_end": period_cfg["end"],
            "first_capture": iso_utc(snapshots[0].captured_at) if snapshots else None,
            "last_capture": iso_utc(snapshots[-1].captured_at) if snapshots else None,
            "certified_intervals": certified_intervals,
        },
        "chains": chains,
        "pairs": pairs,
        "breaks": breaks,
        "missing_slots": missing_slots,
        "certified_profile": attestation,
        "naive_head_tail": naive_diagnostic,
        "scrapes": [snapshot_summary(snap) for snap in snapshots]
        + [snapshot_summary(profile) for profile in profiles],
    }


def _build_chains(
    pairs: list[dict[str, Any]],
    snapshots: list[Snapshot],
    station_cfg: dict[str, Any],
    threshold_seconds: float,
) -> list[dict[str, Any]]:
    chains: list[dict[str, Any]] = []
    run: list[dict[str, Any]] = []

    def flush(run_pairs: list[dict[str, Any]]) -> None:
        if not run_pairs:
            return
        views = [(points_from_pair_dicts(pair), int(pair["count_delta"])) for pair in run_pairs]
        points, denom = aggregate_delta_views(views)
        first_index = run_pairs[0]["index"]
        opening_snapshot = snapshots[first_index]
        verdict = evaluate_threshold(points, denom, threshold_seconds, station_cfg)
        chains.append(
            {
                "identity": run_pairs[0]["identity_from"],
                "interval": [run_pairs[0]["start"], run_pairs[-1]["end"]],
                "denominator": denom,
                "verdict": verdict,
                "opening_snapshot": {
                    "source_ref": opening_snapshot.source_ref,
                    "captured_at": iso_utc(opening_snapshot.captured_at),
                    "count": opening_snapshot.count,
                },
                "pair_indices": [pair["index"] for pair in run_pairs],
            }
        )

    for pair in pairs:
        if pair["certified"]:
            run.append(pair)
        else:
            flush(run)
            run = []
    flush(run)
    return chains


def _naive_head_tail(
    snapshots: list[Snapshot],
    threshold_seconds: float,
    station_cfg: dict[str, Any],
    has_break: bool,
) -> dict[str, Any] | None:
    if not has_break or len(snapshots) < 2:
        return None
    head = snapshots[0]
    tail = snapshots[-1]
    delta_points, count_delta, _ = delta_between(head, tail)
    monotonic = count_delta >= 0 and all(point.cumulative >= -1e-6 for point in delta_points)
    naive_verdict = evaluate_threshold(
        delta_points, max(count_delta, 0), threshold_seconds, station_cfg
    )
    return {
        "head_source_ref": head.source_ref,
        "tail_source_ref": tail.source_ref,
        "head_captured_at": iso_utc(head.captured_at),
        "tail_captured_at": iso_utc(tail.captured_at),
        "head_count": head.count,
        "tail_count": tail.count,
        "head_tail_count_growth": count_delta,
        "buckets_monotonic_across_endpoints": monotonic,
        "naive_verdict": naive_verdict,
        "certified": False,
        "rejection_reason": (
            "头尾抓取跨越进程身份断点且中间有缺抓；累计桶的端点递增不能证明"
            "跨断点增长属于同一连续认证段，故该端点差不得计入共有窗。"
        ),
    }


def _build_attestation(
    profiles: list[Snapshot],
    regular_points: list[BucketPoint],
    regular_denominator: int,
    threshold_seconds: float,
    station_cfg: dict[str, Any],
) -> dict[str, Any] | None:
    if not profiles:
        return None
    profile = sorted(profiles, key=lambda snap: snap.captured_at)[-1]
    verdict = evaluate_threshold(
        profile.buckets, profile.count, threshold_seconds, station_cfg
    )
    regular_map = {point.le_value: as_int_count(point.cumulative) for point in regular_points}
    checks: list[dict[str, Any]] = []
    count_match = profile.count == regular_denominator
    checks.append(
        {"check": "profile_count_matches_certified_segment_denominator",
         "ok": count_match, "profile_count": profile.count,
         "segment_denominator": regular_denominator}
    )
    shared_boundary_ok = True
    for point in profile.buckets:
        if point.le_value in regular_map:
            match = as_int_count(point.cumulative) == regular_map[point.le_value]
            shared_boundary_ok = shared_boundary_ok and match
            checks.append(
                {"check": f"shared_bucket_le={point.le_label}", "ok": match,
                 "profile_cumulative": as_int_count(point.cumulative),
                 "regular_cumulative": regular_map[point.le_value]}
            )
    checks.append({"check": "shared_bucket_counts_consistent", "ok": shared_boundary_ok})
    return {
        "source_ref": profile.source_ref,
        "bundle_id": profile.bundle_id,
        "captured_at": iso_utc(profile.captured_at),
        "arrived_at": profile.arrived_at,
        "applies_to_period": profile.applies_to_period,
        "applies_to_segment": profile.applies_to_segment,
        "count": profile.count,
        "consistent": all(check["ok"] for check in checks),
        "checks": checks,
        "verdict": verdict,
    }


# ---------------------------------------------------------------------------
# Joint shared-window table
# ---------------------------------------------------------------------------


def _constraint_for_station(
    station_id: str,
    station_report: dict[str, Any],
    contribution_verdict: dict[str, Any],
) -> dict[str, Any]:
    cfg_display = station_report["bucket_unit_display"]
    target = contribution_verdict["target"]
    return {
        "station_id": station_id,
        "display_name": station_report["display_name"],
        "metric": station_report["metric"],
        "bucket_unit": station_report["bucket_unit"],
        "reason": "THRESHOLD_NOT_ALIGNED_WITH_CERTIFIED_BUCKET",
        "target_display": target["display"],
        "lower_bound": contribution_verdict["lower"],
        "upper_bound": contribution_verdict["upper"],
        "lower_bucket": contribution_verdict["lower_bucket"],
        "upper_bucket": contribution_verdict["upper_bucket"],
        "missing_aligned_boundary": {
            "threshold_seconds": target["threshold_seconds"],
            "station_unit_boundary": target["target_in_bucket_unit"],
            "display": target["display"],
        },
        "rule": "阈值落在两个已认证桶之间时，只能发布两桶累计值夹住的区间。",
    }


def build_joint(
    period_cfg: dict[str, Any],
    station_reports: dict[str, dict[str, Any]],
    station_order: list[str],
    threshold_seconds: float,
) -> dict[str, Any]:
    participating = [sid for sid in station_order if sid in station_reports]
    base = {
        "period_id": period_cfg["id"],
        "threshold_seconds": threshold_seconds,
        "participating_stations": participating,
    }

    if len(participating) == 0:
        return {**base, "status": "no_data", "compliant_exact": None, "bounds": None,
                "display": "无抓取数据", "constraints": [], "shared_window": None}

    if len(participating) == 1:
        sid = participating[0]
        report = station_reports[sid]
        verdict = report["primary_verdict"]
        return {
            **base,
            "status": "single_station_window",
            "compliant_exact": verdict["exact"] if verdict["status"] == "exact" else None,
            "bounds": {"lower": verdict["lower"], "upper": verdict["upper"]},
            "display": "单站观测窗，不构成两站共有窗，不发布两站合计",
            "station_verdicts": {sid: _verdict_view(report, verdict, "station_only")},
            "denominators_by_station": {sid: report["denominator_certified"]},
            "constraints": (
                [_constraint_for_station(sid, report, verdict)]
                if verdict["status"] == "interval"
                else []
            ),
            "shared_window": None,
            "note": "该时段仅一个站提供离线抓取；单站分母、覆盖窗与认定见 stations 明细。",
        }

    key_maps: dict[str, dict[tuple[str, str], dict[str, Any]]] = {}
    for sid in participating:
        key_maps[sid] = {
            (pair["start"], pair["end"]): pair
            for pair in station_reports[sid]["pairs"]
            if pair["certified"]
        }

    common_keys = set(key_maps[participating[0]])
    for sid in participating[1:]:
        common_keys &= set(key_maps[sid])
    common_intervals = sorted(common_keys)

    if not common_intervals:
        return {
            **base,
            "status": "no_shared_certified_window",
            "compliant_exact": None,
            "bounds": None,
            "display": "两站没有同一边界网格上的共同认证窗，不发布合计",
            "constraints": [],
            "shared_window": {"intervals": []},
            "station_verdicts": {},
            "denominators_by_station": {
                sid: station_reports[sid]["denominator_certified"] for sid in participating
            },
            "excluded_intervals": _excluded_intervals(participating, station_reports, common_keys),
            "note": "各站断点/缺抓导致共有有效窗为空；单站数据仍可分别查询。",
        }

    shared_window = {
        "intervals": [[start, end] for start, end in common_intervals],
        "start": common_intervals[0][0],
        "end": common_intervals[-1][1],
        "basis": "两站在相同抓取边界上均连续认证的相邻段交集",
    }

    station_contributions: dict[str, dict[str, Any]] = {}
    constraints: list[dict[str, Any]] = []
    denominator_by_station: dict[str, int] = {}
    lower_sum = 0
    upper_sum = 0
    exact_sum = 0
    all_exact = True

    for sid in participating:
        report = station_reports[sid]
        shared_pairs = [key_maps[sid][key] for key in common_intervals]
        shared_views = [
            (points_from_pair_dicts(pair), int(pair["count_delta"])) for pair in shared_pairs
        ]
        shared_points, shared_denominator = aggregate_delta_views(shared_views)
        shared_verdict = evaluate_threshold(
            shared_points, shared_denominator, threshold_seconds,
            _station_cfg_from_report(report),
        )
        denominator_by_station[sid] = shared_denominator

        attestation = report.get("certified_profile")
        use_profile = (
            attestation is not None
            and attestation["consistent"]
            and attestation["verdict"]["status"] == "exact"
            and attestation["count"] == shared_denominator
        )
        if use_profile:
            contribution = attestation["verdict"]
            basis = "certified_profile_over_shared_segment"
        else:
            contribution = shared_verdict
            basis = "shared_certified_pair_deltas"

        station_contributions[sid] = _verdict_view(report, contribution, basis)

        if contribution["status"] == "exact":
            exact_sum += int(contribution["exact"])
            lower_sum += int(contribution["exact"])
            upper_sum += int(contribution["exact"])
        else:
            all_exact = False
            lower_sum += int(contribution["lower"])
            upper_sum += int(contribution["upper"])
            constraints.append(_constraint_for_station(sid, report, contribution))

    excluded = _excluded_intervals(participating, station_reports, common_keys)

    if all_exact:
        joint_status = "exact"
        joint: dict[str, Any] = {
            **base,
            "status": "exact",
            "compliant_exact": exact_sum,
            "bounds": {"lower": exact_sum, "upper": exact_sum},
            "display": f"两站共有窗内达标确数 {exact_sum} 件",
        }
    else:
        joint_status = "interval"
        joint = {
            **base,
            "status": "interval",
            "compliant_exact": None,
            "bounds": {"lower": lower_sum, "upper": upper_sum},
            "display": f"两站共有窗内达标件数仅可证 {lower_sum}–{upper_sum} 件，不显示确定值",
        }

    joint.update(
        {
            "shared_window": shared_window,
            "denominators_by_station": denominator_by_station,
            "station_verdicts": station_contributions,
            "constraints": constraints,
            "excluded_intervals": excluded,
            "arithmetic": {
                "lower": {
                    sid: station_contributions[sid]["lower"] for sid in participating
                },
                "upper": {
                    sid: station_contributions[sid]["upper"] for sid in participating
                },
                "exact": {
                    sid: station_contributions[sid].get("exact") for sid in participating
                },
            },
        }
    )
    return joint


def _station_cfg_from_report(report: dict[str, Any]) -> dict[str, Any]:
    return {
        "bucket_unit": report.get("bucket_unit"),
        "bucket_unit_display": report.get("bucket_unit_display"),
        "to_seconds": 0.001 if report.get("bucket_unit") == "ms" else 1.0,
        "metric": report.get("metric"),
    }


def _verdict_view(report: dict[str, Any], verdict: dict[str, Any], basis: str) -> dict[str, Any]:
    return {
        "station_id": report["station_id"],
        "display_name": report["display_name"],
        "basis": basis,
        "status": verdict["status"],
        "exact": verdict["exact"],
        "lower": verdict["lower"],
        "upper": verdict["upper"],
        "exact_reason": verdict.get("exact_reason"),
        "lower_bucket": verdict.get("lower_bucket"),
        "upper_bucket": verdict.get("upper_bucket"),
        "target": verdict.get("target"),
        "headline": verdict_headline(verdict),
    }


def _excluded_intervals(
    participating: list[str],
    station_reports: dict[str, dict[str, Any]],
    common_keys: set[tuple[str, str]],
) -> list[dict[str, Any]]:
    excluded: list[dict[str, Any]] = []
    for sid in participating:
        for pair in station_reports[sid]["pairs"]:
            key = (pair["start"], pair["end"])
            if pair["certified"] and key not in common_keys:
                excluded.append(
                    {
                        "station_id": sid,
                        "interval": [pair["start"], pair["end"]],
                        "count_delta": pair["count_delta"],
                        "reason": "该认证段在其他站没有同边界的共同认证段，不进入两站共有窗合计",
                    }
                )
            elif not pair["certified"]:
                excluded.append(
                    {
                        "station_id": sid,
                        "interval": [pair["start"], pair["end"]],
                        "count_delta": None,
                        "reason": "跨断点增长未获认证（" + ",".join(pair["reasons"]) + "），对共有窗无贡献",
                        "reasons": pair["reasons"],
                    }
                )
    return excluded


# ---------------------------------------------------------------------------
# Issue assembly
# ---------------------------------------------------------------------------


def build_issue(root: Any, spec: dict[str, Any], issue: dict[str, Any]) -> dict[str, Any]:
    bundles = load_bundles(root, issue["bundles"])
    station_cfgs = spec["stations"]
    station_order = [sid for sid in spec.get("station_order", list(station_cfgs.keys()))]
    threshold = float(spec["threshold_seconds"])

    periods_out: list[dict[str, Any]] = []
    for period_id in issue["periods"]:
        period_cfg = next(period for period in spec["periods"] if period["id"] == period_id)
        snapshots_by_station: dict[str, list[Snapshot]] = defaultdict(list)
        profiles_by_station: dict[str, list[Snapshot]] = defaultdict(list)
        for bundle in bundles:
            for snapshot in bundle.snapshots:
                if snapshot.period_id != period_id:
                    continue
                if snapshot.station_id not in station_cfgs:
                    raise KeyError(
                        f"档案中出现 spec 未声明的站 {snapshot.station_id!r} "
                        f"（{snapshot.source_ref}）"
                    )
                if snapshot.role == "certified_profile":
                    profiles_by_station[snapshot.station_id].append(snapshot)
                else:
                    snapshots_by_station[snapshot.station_id].append(snapshot)

        station_reports: dict[str, dict[str, Any]] = {}
        for sid in station_order:
            if sid not in snapshots_by_station:
                continue
            station_reports[sid] = analyze_station(
                sid,
                station_cfgs[sid],
                period_cfg,
                snapshots_by_station[sid],
                profiles_by_station.get(sid, []),
                threshold,
            )

        joint = build_joint(period_cfg, station_reports, station_order, threshold)
        periods_out.append(
            {
                "period_id": period_id,
                "label": period_cfg["label"],
                "start": period_cfg["start"],
                "end": period_cfg["end"],
                "station_order": [sid for sid in station_order if sid in station_reports],
                "stations": station_reports,
                "joint": joint,
            }
        )

    fingerprint_payload = {
        "spec_threshold_seconds": threshold,
        "spec_stations": station_cfgs,
        "spec_periods": spec["periods"],
        "issue": {key: issue[key] for key in ("id", "edition", "bundles", "periods", "issued_at")},
        "bundles": [
            {
                "bundle_id": bundle.bundle_id,
                "files": [
                    {"path": entry["path"], "sha256": entry["sha256"]}
                    for entry in bundle.manifest["files"]
                ],
            }
            for bundle in bundles
        ],
    }

    return {
        "report_schema": "waiting-compliance-report/1",
        "report_id": issue["id"],
        "edition": issue.get("edition"),
        "title": spec["title"],
        "issued_at": issue["issued_at"],
        "summary_note": issue.get("summary_note"),
        "threshold_seconds": threshold,
        "threshold_display": spec.get("threshold_display"),
        "caliber": {
            "source": "offline Prometheus text exposition dumps re-parsed with prometheus_client",
            "joint_basis": "intersection of certified scrape intervals on the shared boundary grid",
            "break_rule": "cross-identity / missing-scrape growth is never certified",
        },
        "input_fingerprint": canonical_fingerprint(fingerprint_payload),
        "bundles": [bundle_index_dict(bundle) for bundle in bundles],
        "periods": periods_out,
    }


def denominator_signature(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Compact deterministic denominator/count signature used by replay checks."""
    signature: list[dict[str, Any]] = []
    for period in report["periods"]:
        station_sig = {
            sid: {
                "denominator": station["denominator_certified"],
                "exact": station["certified_exact_compliant"],
                "primary": {
                    "status": station["primary_verdict"]["status"],
                    "lower": station["primary_verdict"]["lower"],
                    "upper": station["primary_verdict"]["upper"],
                    "exact": station["primary_verdict"]["exact"],
                },
            }
            for sid, station in period["stations"].items()
        }
        joint = period["joint"]
        signature.append(
            {
                "period_id": period["period_id"],
                "stations": station_sig,
                "joint_status": joint["status"],
                "joint_exact": joint.get("compliant_exact"),
                "joint_bounds": joint.get("bounds"),
            }
        )
    return signature
