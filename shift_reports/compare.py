"""Build shift- and category-stratified comparisons with explicit evidence status."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .model import (
    Capture,
    ReportError,
    ReportPolicy,
    ShiftSchedule,
    coalesce_partial_captures,
    normalize_captures,
)

COMPARISON_COLUMNS = (
    "record_type",
    "record_id",
    "release_id",
    "shift",
    "shift_position",
    "night",
    "category",
    "window",
    "treatment_line",
    "line",
    "control_lines",
    "jobs",
    "timeouts",
    "rate",
    "control_jobs",
    "control_timeouts",
    "control_rate",
    "difference_pp",
    "relative_change",
    "status",
    "publishable",
    "evidence_claim",
    "stage",
    "capture_ids",
    "calculation",
    "detail",
)


def _rate(jobs: int, timeouts: int) -> Optional[float]:
    if jobs == 0:
        return None
    return timeouts / jobs


def _round(value: Optional[float], digits: int = 12) -> Optional[float]:
    if value is None:
        return None
    return round(value, digits)



def _pct(value: Optional[float]) -> str:
    if value is None:
        return "n/a"
    return f"{_round(value * 100.0, 6)}%"


def _raw_ids(capture: Capture) -> List[str]:
    return capture.capture_id.split("+")


def _capture_summary(capture: Optional[Capture]) -> Dict[str, Any]:
    if capture is None:
        return {
            "present": False,
            "jobs": 0,
            "timeouts": 0,
            "rate": None,
            "complete": False,
            "capture_ids": [],
            "window": None,
        }
    return {
        "present": True,
        "jobs": capture.jobs,
        "timeouts": capture.timeouts,
        "rate": _round(capture.rate),
        "complete": capture.complete,
        "capture_ids": _raw_ids(capture),
        "window": capture.window,
    }


def _pool(captures: Sequence[Capture]) -> Dict[str, Any]:
    if not captures:
        return {
            "present": False,
            "lines": [],
            "jobs": 0,
            "timeouts": 0,
            "rate": None,
            "complete": False,
            "capture_ids": [],
        }
    return {
        "present": True,
        "lines": sorted({capture.line for capture in captures}),
        "jobs": sum(capture.jobs for capture in captures),
        "timeouts": sum(capture.timeouts for capture in captures),
        "rate": _round(_rate(
            sum(capture.jobs for capture in captures),
            sum(capture.timeouts for capture in captures),
        )),
        "complete": all(capture.complete for capture in captures),
        "capture_ids": sorted(
            capture_id
            for capture in captures
            for capture_id in _raw_ids(capture)
        ),
    }




def _comparison_id(treatment_line: str, shift: str, category: str, window: str) -> str:
    return f"cmp:{treatment_line}:{shift}:{category}:{window}"


def _stage(schedule: ShiftSchedule, line: str, shift: str) -> str:
    if not schedule.is_changed(line, shift):
        return "pre_change"
    if schedule.changeovers.get(line) == shift:
        return "rollout"
    return "post_change"


def _phase_rows(schedule: ShiftSchedule) -> List[Dict[str, Any]]:
    rows = []
    for shift in schedule.order:
        changed = schedule.changed_lines(shift)
        rollout_lines = [
            line for line in changed
            if schedule.changeovers.get(line) == shift
        ]
        if not changed:
            stage = "pre_change"
        elif rollout_lines:
            stage = "rollout"
        else:
            stage = "post_change"
        rows.append({
            "shift": shift,
            "shift_position": schedule.shift_index(shift),
            "night": shift in schedule.night_shifts,
            "stage": stage,
            "changed_lines": list(changed),
            "rollout_lines": rollout_lines,
            "unchanged_lines": list(schedule.unchanged_lines(shift)),
            "has_same_shift_control": bool(schedule.unchanged_lines(shift)),
        })
    return rows


def _baseline_rows(
    release_id: str,
    schedule: ShiftSchedule,
    effective: Sequence[Capture],
    policy: ReportPolicy,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Pre-change reference material for every line and category.

    Baselines are never compared against another shift. They answer "what did
    this line look like before it changed?" and whether the observation is
    sufficient to use as a reference.
    """
    baseline_rows: List[Dict[str, Any]] = []
    shift_rows: List[Dict[str, Any]] = []
    categories = sorted({capture.category for capture in effective})
    for line in schedule.lines_for(schedule.order[0]):
        before = schedule.before_shifts(line)
        for category in categories:
            captures = [
                capture for capture in effective
                if capture.line == line
                and capture.category == category
                and capture.shift in before
                and capture.window == capture.shift
            ]
            jobs = sum(capture.jobs for capture in captures)
            timeouts = sum(capture.timeouts for capture in captures)
            complete = bool(captures) and all(
                capture.complete for capture in captures
            )
            if not captures:
                status = "no_pre_change_capture"
            elif not complete:
                status = "partial_window"
            elif jobs < policy.min_jobs:
                status = "insufficient_observation"
            else:
                status = "complete"
            baseline_rows.append({
                "record_type": "baseline",
                "record_id": f"base:{line}:{category}",
                "release_id": release_id,
                "shift": ",".join(before),
                "shift_position": -1,
                "night": False,
                "category": category,
                "window": ",".join(before),
                "treatment_line": "",
                "line": line,
                "control_lines": [],
                "jobs": jobs,
                "timeouts": timeouts,
                "rate": _round(_rate(jobs, timeouts)),
                "control_jobs": None,
                "control_timeouts": None,
                "control_rate": None,
                "difference_pp": None,
                "relative_change": None,
                "status": status,
                "publishable": status == "complete",
                "stage": "pre_change",
                "capture_ids": sorted(
                    capture_id
                    for capture in captures
                    for capture_id in _raw_ids(capture)
                ),
                "calculation": (
                    f"{timeouts}/{jobs} = {_pct(_rate(jobs, timeouts))}; "
                    f"pre-change shifts: {', '.join(before) or 'none'}"
                ),
                "detail": {
                    "shifts": list(before),
                    "complete": complete,
                    "min_jobs": policy.min_jobs,
                    "captures": [
                        capture.to_dict() for capture in captures
                    ],
                },
            })
            for shift in before:
                shift_captures = [
                    capture for capture in captures if capture.shift == shift
                ]
                shift_jobs = sum(
                    capture.jobs for capture in shift_captures
                )
                shift_timeouts = sum(
                    capture.timeouts for capture in shift_captures
                )
                shift_complete = bool(shift_captures) and all(
                    capture.complete for capture in shift_captures
                )
                shift_rows.append({
                    "record_type": "baseline_shift",
                    "record_id": f"base:{line}:{shift}:{category}",
                    "release_id": release_id,
                    "shift": shift,
                    "shift_position": schedule.shift_index(shift),
                    "night": shift in schedule.night_shifts,
                    "category": category,
                    "window": shift,
                    "treatment_line": "",
                    "line": line,
                    "control_lines": [],
                    "jobs": shift_jobs,
                    "timeouts": shift_timeouts,
                    "rate": _round(_rate(shift_jobs, shift_timeouts)),
                    "control_jobs": None,
                    "control_timeouts": None,
                    "control_rate": None,
                    "difference_pp": None,
                    "relative_change": None,
                    "status": (
                        "complete" if shift_complete else "partial_window"
                    ),
                    "publishable": shift_complete,
                    "stage": "pre_change",
                    "capture_ids": sorted(
                        capture_id
                        for capture in shift_captures
                        for capture_id in _raw_ids(capture)
                    ),
                    "calculation": (
                        f"{shift_timeouts}/{shift_jobs} = "
                        f"{_pct(_rate(shift_jobs, shift_timeouts))}"
                    ),
                    "detail": {
                        "complete": shift_complete,
                        "captures": [
                            capture.to_dict() for capture in shift_captures
                        ],
                    },
                })
    baseline_rows.sort(key=lambda row: (row["line"], row["category"]))
    shift_rows.sort(key=lambda row: (
        row["shift_position"], row["line"], row["category"],
    ))
    return baseline_rows, shift_rows


def _comparison_status(
    treatment: Optional[Capture],
    controls: Sequence[Capture],
    changed_unchanged_lines: Sequence[str],
    policy: ReportPolicy,
) -> Tuple[str, List[str]]:
    reasons: List[str] = []
    if not changed_unchanged_lines:
        reasons.append("all scheduled lines had changed on this shift")
        if treatment is None:
            reasons.append("no capture for the changed line in this window")
        return "no_same_shift_control", reasons
    if treatment is None:
        reasons.append("no capture for the changed line in this comparison window")
        return "missing_treatment_capture", reasons
    if not controls:
        reasons.append("no capture for an unchanged line in this comparison window")
        return "control_capture_missing", reasons

    incomplete = [
        capture.capture_id
        for capture in [treatment, *controls]
        if not capture.complete
    ]
    if incomplete and policy.require_complete_window:
        reasons.append(
            "comparison window is partial for capture(s): " + ", ".join(incomplete)
        )
        return "partial_window", reasons

    if treatment.jobs < policy.min_jobs:
        reasons.append(
            f"changed line has {treatment.jobs} jobs, below minimum "
            f"{policy.min_jobs}"
        )
        return "treatment_below_min_jobs", reasons

    control_jobs = sum(capture.jobs for capture in controls)
    if control_jobs < policy.min_jobs:
        reasons.append(
            f"same-shift control has {control_jobs} jobs, below minimum "
            f"{policy.min_jobs}"
        )
        return "control_below_min_jobs", reasons

    return "comparable", reasons


def _comparison_row(
    release_id: str,
    schedule: ShiftSchedule,
    policy: ReportPolicy,
    shift: str,
    category: str,
    window: str,
    treatment_line: str,
    treatment: Optional[Capture],
    controls: Sequence[Capture],
    unchanged_lines: Sequence[str],
    capture_audit_index: Mapping[str, Mapping[str, Any]],
) -> Dict[str, Any]:
    control_summary = _pool(controls)
    treatment_summary = _capture_summary(treatment)
    status, reasons = _comparison_status(
        treatment, controls, unchanged_lines, policy
    )

    difference: Optional[float] = None
    difference_pp: Optional[float] = None
    relative_change: Optional[float] = None
    calculation = "not evaluated: insufficient capture"
    if treatment is not None and controls:
        treatment_rate = _rate(treatment.jobs, treatment.timeouts)
        control_rate = _rate(
            sum(capture.jobs for capture in controls),
            sum(capture.timeouts for capture in controls),
        )
        if treatment_rate is not None and control_rate is not None:
            difference = treatment_rate - control_rate
            difference_pp = difference * 100.0
            if control_rate != 0:
                relative_change = difference / control_rate
            calculation = (
                f"({treatment.timeouts}/{treatment.jobs}) - "
                f"({sum(capture.timeouts for capture in controls)}/"
                f"{sum(capture.jobs for capture in controls)}) = "
                f"{_pct(treatment_rate)} - {_pct(control_rate)} = "
                f"{_round(difference_pp, 6)} pp"
            )
            if relative_change is not None:
                calculation += f"; relative {_pct(relative_change)}"

    raw_ids = []
    if treatment is not None:
        raw_ids.extend(treatment.capture_id.split("+"))
    raw_ids.extend(control_summary["capture_ids"])

    return {
        "record_type": "comparison",
        "record_id": _comparison_id(treatment_line, shift, category, window),
        "release_id": release_id,
        "shift": shift,
        "shift_position": schedule.shift_index(shift),
        "night": shift in schedule.night_shifts,
        "category": category,
        "window": window,
        "treatment_line": treatment_line,
        "line": treatment_line,
        "control_lines": list(control_summary["lines"]),
        "jobs": treatment_summary["jobs"],
        "timeouts": treatment_summary["timeouts"],
        "rate": treatment_summary["rate"],
        "control_jobs": control_summary["jobs"],
        "control_timeouts": control_summary["timeouts"],
        "control_rate": control_summary["rate"],
        "difference_pp": _round(difference_pp),
        "relative_change": _round(relative_change),
        "status": status,
        "publishable": status == "comparable",
        "evidence_claim": (
            "confirmed_change" if status == "comparable"
            else "not_established"
        ),
        "stage": _stage(schedule, treatment_line, shift),
        "capture_ids": sorted(raw_ids),
        "calculation": calculation,
        "reasons": reasons,
        "treatment": treatment_summary,
        "control": control_summary,
        "comparison_basis": {
            "numerator": "timeouts",
            "denominator": "jobs",
            "rate": "timeouts / jobs",
            "difference": "treatment rate - pooled same-shift control rate",
            "difference_pp": "difference * 100",
            "relative_change": "(treatment rate - control rate) / control rate",
            "min_jobs": policy.min_jobs,
            "require_complete_window": policy.require_complete_window,
        },
        "detail": {
            "treatment": treatment_summary,
            "control": control_summary,
            "reasons": reasons,
            "comparison_basis": {
                "numerator": "timeouts",
                "denominator": "jobs",
                "difference_pp": "difference * 100",
                "relative_change": (
                    "(treatment rate - control rate) / control rate"
                ),
                "min_jobs": policy.min_jobs,
                "require_complete_window": policy.require_complete_window,
            },
            "captures": [
                capture_audit_index[capture_id]
                for capture_id in raw_ids
                if capture_id in capture_audit_index
            ],
        },
        "capture_detail": [
            capture_audit_index[capture_id]
            for capture_id in raw_ids
            if capture_id in capture_audit_index
        ],
    }


def _capture_row(
    release_id: str,
    schedule: ShiftSchedule,
    capture: Capture,
    audit: Mapping[str, Any],
) -> Dict[str, Any]:
    return {
        "record_type": "raw_capture",
        "record_id": f"raw:{capture.capture_id}",
        "release_id": release_id,
        "shift": capture.shift,
        "shift_position": schedule.shift_index(capture.shift),
        "night": capture.shift in schedule.night_shifts,
        "category": capture.category,
        "window": capture.window,
        "treatment_line": "",
        "line": capture.line,
        "control_lines": [],
        "jobs": capture.jobs,
        "timeouts": capture.timeouts,
        "rate": _round(capture.rate),
        "control_jobs": None,
        "control_timeouts": None,
        "control_rate": None,
        "difference_pp": None,
        "relative_change": None,
        "status": audit["reason"],
        "publishable": bool(audit["included"]),
        "stage": "",
        "capture_ids": _raw_ids(capture),
        "calculation": (
            f"{capture.timeouts}/{capture.jobs} = "
            f"{_pct(capture.rate)} ({capture.source})"
        ),
        "detail": capture.to_dict(),
    }


def _effective_capture_row(
    release_id: str,
    schedule: ShiftSchedule,
    capture: Capture,
) -> Dict[str, Any]:
    return {
        "record_type": "effective_capture",
        "record_id": f"eff:{capture.capture_id}",
        "release_id": release_id,
        "shift": capture.shift,
        "shift_position": schedule.shift_index(capture.shift),
        "night": capture.shift in schedule.night_shifts,
        "category": capture.category,
        "window": capture.window,
        "treatment_line": "",
        "line": capture.line,
        "control_lines": [],
        "jobs": capture.jobs,
        "timeouts": capture.timeouts,
        "rate": _round(capture.rate),
        "control_jobs": None,
        "control_timeouts": None,
        "control_rate": None,
        "difference_pp": None,
        "relative_change": None,
        "status": "complete" if capture.complete else "partial_window",
        "publishable": capture.complete,
        "stage": "",
        "capture_ids": _raw_ids(capture),
        "calculation": (
            f"{capture.timeouts}/{capture.jobs} = "
            f"{_pct(capture.rate)}; "
            f"{'complete' if capture.complete else 'partial shards only'}"
        ),
        "detail": capture.to_dict(),
    }


def _composition_rows(
    release_id: str,
    schedule: ShiftSchedule,
    captures: Sequence[Capture],
) -> List[Dict[str, Any]]:
    """Reference composition, calculated only within an exact window.

    Overlapping windows are never pooled. That keeps a late, narrow capture
    from changing a broader comparison it does not cover.
    """
    groups: Dict[Tuple[str, str, str], Dict[str, Capture]] = {}
    for capture in captures:
        key = (capture.shift, capture.line, capture.window)
        groups.setdefault(key, {})[capture.category] = capture

    rows: List[Dict[str, Any]] = []
    for key in sorted(groups, key=lambda item: (
        schedule.shift_index(item[0]), item[1], item[2],
    )):
        shift, line, window = key
        category_captures = groups[key]
        jobs = sum(capture.jobs for capture in category_captures.values())
        timeouts = sum(capture.timeouts for capture in category_captures.values())
        complete = all(
            capture.complete for capture in category_captures.values()
        )
        for category in sorted(category_captures):
            capture = category_captures[category]
            rows.append({
                "record_type": "composition",
                "record_id": f"mix:{line}:{shift}:{category}:{window}",
                "release_id": release_id,
                "shift": shift,
                "shift_position": schedule.shift_index(shift),
                "night": shift in schedule.night_shifts,
                "category": category,
                "window": window,
                "treatment_line": "",
                "line": line,
                "control_lines": [],
                "jobs": capture.jobs,
                "timeouts": capture.timeouts,
                "rate": _round(capture.rate),
                "control_jobs": jobs,
                "control_timeouts": timeouts,
                "control_rate": _round(_rate(jobs, timeouts)),
                "difference_pp": None,
                "relative_change": None,
                "status": "complete" if complete else "partial_window",
                "publishable": complete,
                "stage": "",
                "capture_ids": _raw_ids(capture),
                "calculation": (
                    f"{capture.timeouts}/{capture.jobs}; "
                    f"job share {_pct(capture.jobs / jobs if jobs else None)}; "
                    f"all-category rate {timeouts}/{jobs} = "
                    f"{_pct(_rate(jobs, timeouts))}"
                ),
                "detail": {
                    "category_jobs": capture.jobs,
                    "category_timeouts": capture.timeouts,
                    "total_jobs": jobs,
                    "total_timeouts": timeouts,
                    "job_share": _round(
                        capture.jobs / jobs if jobs else None
                    ),
                    "overall_rate": _round(_rate(jobs, timeouts)),
                    "complete": complete,
                },
            })
        rows.append({
            "record_type": "composition_overall",
            "record_id": f"mix:{line}:{shift}:all:{window}",
            "release_id": release_id,
            "shift": shift,
            "shift_position": schedule.shift_index(shift),
            "night": shift in schedule.night_shifts,
            "category": "all",
            "window": window,
            "treatment_line": "",
            "line": line,
            "control_lines": [],
            "jobs": jobs,
            "timeouts": timeouts,
            "rate": _round(_rate(jobs, timeouts)),
            "control_jobs": None,
            "control_timeouts": None,
            "control_rate": None,
            "difference_pp": None,
            "relative_change": None,
            "status": "complete" if complete else "partial_window",
            "publishable": complete,
            "stage": "",
            "capture_ids": sorted(
                capture_id
                for capture in category_captures.values()
                for capture_id in _raw_ids(capture)
            ),
            "calculation": (
                f"sum category timeouts / sum category jobs = "
                f"{timeouts}/{jobs} = {_pct(_rate(jobs, timeouts))}"
            ),
            "detail": {
                "categories": sorted(category_captures),
                "category_jobs": {
                    category: category_captures[category].jobs
                    for category in sorted(category_captures)
                },
                "category_timeouts": {
                    category: category_captures[category].timeouts
                    for category in sorted(category_captures)
                },
                "complete": complete,
            },
        })
    return rows


def build_daily_report(
    release_id: str,
    captures: Iterable[Capture],
    schedule: ShiftSchedule,
    policy: ReportPolicy,
    generated_at: Optional[datetime] = None,
    note: str = "",
) -> Dict[str, Any]:
    """Build a self-contained daily report and detail rows."""
    normalized = normalize_captures(captures, schedule)
    effective, audit = coalesce_partial_captures(normalized)
    audit_index = {row["capture_id"]: row for row in audit}

    generated = generated_at or datetime.now(timezone.utc)
    if generated.tzinfo is None:
        generated = generated.replace(tzinfo=timezone.utc)
    generated_text = generated.isoformat()

    categories = sorted({capture.category for capture in effective})
    shifts = schedule.order
    windows = sorted({capture.window for capture in effective})
    for shift in shifts:
        if shift not in windows:
            windows.append(shift)

    group_rows: List[Dict[str, Any]] = []
    group_index: Dict[Tuple[str, str, str], List[Capture]] = {}
    for capture in effective:
        group_index.setdefault((capture.shift, capture.category), []).append(
            capture
        )

    def captures_for(shift: str, category: str, window: str) -> List[Capture]:
        return [
            capture
            for capture in group_index.get((shift, category), [])
            if capture.window == window
        ]

    all_groups: List[Tuple[str, str, str]] = []
    observed_keys = sorted(
        {(capture.shift, capture.category, capture.window) for capture in effective},
        key=lambda item: (
            schedule.shift_index(item[0]), item[1], item[2],
        ),
    )
    all_groups.extend(observed_keys)
    # A changed shift with no capture at all is still an explicit evidence gap.
    for shift in shifts:
        for category in categories:
            if (shift, category, shift) not in observed_keys:
                all_groups.append((shift, category, shift))

    seen_groups = set()
    for shift, category, window in all_groups:
        if (shift, category, window) in seen_groups:
            continue
        seen_groups.add((shift, category, window))
        group_captures = captures_for(shift, category, window)
        line_rows = []
        for line in schedule.lines_for(shift):
            capture = next(
                (item for item in group_captures if item.line == line), None
            )
            line_rows.append({
                "line": line,
                "changed": schedule.is_changed(line, shift),
                "capture": _capture_summary(capture),
            })
        changed = schedule.changed_lines(shift)
        unchanged = schedule.unchanged_lines(shift)
        group_rows.append({
            "group_id": f"grp:{shift}:{category}:{window}",
            "shift": shift,
            "shift_position": schedule.shift_index(shift),
            "night": shift in schedule.night_shifts,
            "category": category,
            "window": window,
            "changed_lines": list(changed),
            "unchanged_lines": list(unchanged),
            "has_same_shift_control": bool(
                unchanged
                and any(
                    item for item in group_captures
                    if item.line in unchanged
                )
            ),
            "lines": line_rows,
            "captures": [
                _capture_summary(item) for item in group_captures
            ],
        })

    comparisons: List[Dict[str, Any]] = []
    for shift, category, window in observed_keys:
        for treatment_line in schedule.changed_lines(shift):
            group_captures = captures_for(shift, category, window)
            treatment = next(
                (item for item in group_captures if item.line == treatment_line),
                None,
            )
            unchanged = schedule.unchanged_lines(shift)
            controls = [
                item for item in group_captures if item.line in unchanged
            ]
            comparisons.append(_comparison_row(
                release_id, schedule, policy, shift, category, window,
                treatment_line, treatment, controls, unchanged, audit_index,
            ))

    # Explicitly surface evidence gaps for every changed shift/category, even
    # when no line has a capture there.
    for shift in shifts:
        changed = schedule.changed_lines(shift)
        for category in categories:
            if any(
                window == shift
                for observed_shift, observed_category, window in observed_keys
                if observed_shift == shift and observed_category == category
            ):
                continue
            for treatment_line in changed:
                comparisons.append(_comparison_row(
                    release_id, schedule, policy, shift, category, shift,
                    treatment_line, None, [], schedule.unchanged_lines(shift),
                    audit_index,
                ))

    comparisons.sort(key=lambda row: (
        row["shift_position"], row["category"], row["window"],
        row["treatment_line"],
    ))

    baseline_rows, baseline_shift_rows = _baseline_rows(
        release_id, schedule, effective, policy
    )
    comparison_summary = []
    for category in categories:
        category_rows = [
            row for row in comparisons if row["category"] == category
        ]
        comparison_summary.append({
            "category": category,
            "publishable": [
                row["record_id"] for row in category_rows
                if row["publishable"]
            ],
            "blocked": [
                row["record_id"] for row in category_rows
                if not row["publishable"]
            ],
            "differences_pp": [
                {
                    "record_id": row["record_id"],
                    "shift": row["shift"],
                    "treatment_line": row["treatment_line"],
                    "difference_pp": row["difference_pp"],
                    "status": row["status"],
                    "publishable": row["publishable"],
                }
                for row in category_rows
                if row["difference_pp"] is not None
            ],
        })

    detail_rows: List[Dict[str, Any]] = []
    for capture in normalized:
        audit_row = audit_index[capture.capture_id]
        detail_rows.append(_capture_row(
            release_id, schedule, capture, audit_row,
        ))
    for capture in effective:
        detail_rows.append(_effective_capture_row(
            release_id, schedule, capture,
        ))
    detail_rows.extend(comparisons)
    detail_rows.extend(baseline_rows)
    detail_rows.extend(baseline_shift_rows)
    detail_rows.extend(_composition_rows(release_id, schedule, effective))
    detail_rows.sort(key=lambda row: (
        row["record_type"], row["shift_position"], row["category"],
        row["window"], row["line"], row["record_id"],
    ))

    report = {
        "schema": "shift_reports.daily.v1",
        "release_id": release_id,
        "generated_at": generated_text,
        "note": note,
        "schedule": schedule.to_dict(),
        "policy": policy.to_dict(),
        "scope": {
            "shifts": list(schedule.order),
            "phases": _phase_rows(schedule),
            "categories": categories,
            "windows": windows,
            "lines": list(schedule.lines_for(schedule.order[0])),
            "changed_lines_by_shift": {
                shift: list(schedule.changed_lines(shift))
                for shift in shifts
            },
            "ungrouped": "none: every capture belongs to an exact comparison window",
            "partial_windows": sorted({
                capture.window for capture in effective if not capture.complete
            }),
            "no_control_shifts": [
                shift for shift in shifts if not schedule.unchanged_lines(shift)
            ],
            "evidence_gaps": [
                {
                    "record_id": row["record_id"],
                    "shift": row["shift"],
                    "category": row["category"],
                    "status": row["status"],
                    "reasons": row["reasons"],
                }
                for row in comparisons if not row["publishable"]
            ],
            "baseline_status": {
                row["record_id"]: row["status"] for row in baseline_rows
            },
        },
        "groups": group_rows,
        "comparisons": comparisons,
        "comparison_summary": comparison_summary,
        "baselines": baseline_rows,
        "baseline_shifts": baseline_shift_rows,
        "capture_audit": list(audit),
        "effective_captures": [
            capture.to_dict() for capture in effective
        ],
        "composition": _composition_rows(release_id, schedule, effective),
        "publication": {
            "publishable_comparison_ids": [
                row["record_id"] for row in comparisons if row["publishable"]
            ],
            "blocked_comparison_ids": [
                row["record_id"] for row in comparisons if not row["publishable"]
            ],
            "notes": [
                "Only status=comparable comparisons may be published as a "
                "confirmed change.",
                "A calculated difference on a blocked row is reference only; "
                "it is not evidence of a difference.",
            ],
        },
        "detail_rows": detail_rows,
    }
    assert_report_consistent(report)
    return report


def assert_report_consistent(report: Mapping[str, Any]) -> None:
    """Fail fast when a report could double-count or mislabel evidence."""
    detail_ids = []
    for row in report["detail_rows"]:
        detail_ids.append(row["record_id"])
    if len(detail_ids) != len(set(detail_ids)):
        raise ReportError("detail export contains duplicate record ids")
    detail_ids_set = set(detail_ids)
    for row in report["comparisons"]:
        if row["record_id"] not in detail_ids_set:
            raise ReportError(
                f"{row['record_id']} is missing from the detail export"
            )
        if row["publishable"] and row["status"] != "comparable":
            raise ReportError(
                f"{row['record_id']} is publishable with status {row['status']}"
            )
        if row["publishable"] != (
            row["evidence_claim"] == "confirmed_change"
        ):
            raise ReportError(
                f"{row['record_id']} has an inconsistent evidence claim"
            )
    raw_ids = {row["capture_id"] for row in report["capture_audit"]}
    for row in report["comparisons"]:
        missing = set(row["capture_ids"]) - raw_ids
        if missing:
            raise ReportError(
                f"{row['record_id']} references unknown captures: "
                + ", ".join(sorted(missing))
            )
