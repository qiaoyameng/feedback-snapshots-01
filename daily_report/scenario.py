"""The end-to-end acceptance scenario from the task brief.

It builds, in-process, the exact story:

* one device in ``America/New_York`` with an 08:00 local shift anchor;
* shift day ``2026-10-31`` contains the DST fall-back night: two records
  show the same wall-clock hour ``01:00-02:00`` but are the two disjoint
  real UTC occurrences (05:00Z and 06:00Z);
* a baseline signed report ``v1`` separates coverage / explicit downtime /
  unobserved and dedups overlapping deliveries;
* a later signed cross-day correction ``C2`` covers both shift days and is
  published as one immutable version (both day accounts atomic);
* a late older supplement ``C1`` (older authority) tries to void the
  corrected ranges; authority ordering plus coverage precedence neutralizes
  it, and the recomputed grid is cell-identical to the signed ``v2``;
* ``v1`` and ``v2`` can each be reopened into independent drafts and
  re-signed without touching the other.

:func:`run_narrative_acceptance` executes every invariant and returns a
machine-readable check list (used by ``python -m daily_report scenario``
and by the pytest suite).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from .model import grids_cell_equal
from .service import DailyReportService
from .store import MemoryStore
from .timegrid import UTC, fallback_repeated_hour_utc

TIMEZONE = "America/New_York"
DEVICE = "dev-7"
DAY_A = date(2026, 10, 31)  # shift day containing the fall-back night
DAY_B = date(2026, 11, 1)  # next shift day

# Expected cell totals (milliseconds), hand-computed from real UTC instants.
EXPECTED_V1_A = {
    "window_ms": 25 * 3600 * 1000,
    "covered_ms": 11 * 3600 * 1000,
    "explicit_downtime_ms": 2 * 3600 * 1000,
    "unobserved_ms": 12 * 3600 * 1000,
    "duplicated_ms": 4 * 3600 * 1000,
}
EXPECTED_V1_B = {
    "window_ms": 24 * 3600 * 1000,
    "covered_ms": 19 * 3600 * 1000,
    "explicit_downtime_ms": 0,
    "unobserved_ms": 5 * 3600 * 1000,
    "duplicated_ms": 0,
}
EXPECTED_V2_A = {
    "window_ms": 25 * 3600 * 1000,
    "covered_ms": 13 * 3600 * 1000,
    "explicit_downtime_ms": 4 * 3600 * 1000,
    "unobserved_ms": 8 * 3600 * 1000,
}
EXPECTED_V2_B = {
    "window_ms": 24 * 3600 * 1000,
    "covered_ms": 21 * 3600 * 1000,
    "explicit_downtime_ms": 1 * 3600 * 1000,
    "unobserved_ms": 2 * 3600 * 1000,
}


def utc(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


@dataclass
class NarrativeScenario:
    service: DailyReportService
    store: MemoryStore
    dst_first: datetime
    dst_second: datetime
    v1: Any = None
    v2: Any = None
    v3: Any = None
    correction_c2: Any = None
    correction_c1: Any = None
    late_intake: Any = None
    draft_v1: Any = None
    draft_v2: Any = None
    head_after_v2: str | None = None
    head_after_c1_intake: str | None = None
    objects: dict[str, Any] = field(default_factory=dict)


def build_narrative_service(store: MemoryStore | None = None) -> NarrativeScenario:
    """Populate a store with the narrative dataset and sign v1/v2."""
    store = store or MemoryStore()
    service = DailyReportService(store)
    service.register_device(DEVICE, timezone=TIMEZONE, anchor_hour=8)

    dst_first, dst_second = fallback_repeated_hour_utc(TIMEZONE, date(2026, 11, 1), 1)
    dst_first_end = dst_first + timedelta(hours=1)
    dst_second_end = dst_second + timedelta(hours=1)

    segments = [
        # Day A (2026-10-31 shift window): initial day shift block.
        {
            "segment_id": "seg-a-daystart",
            "device_id": DEVICE,
            "start": utc(2026, 10, 31, 12),
            "end": utc(2026, 10, 31, 16),
            "source": "gateway",
        },
        # Night shift block leading into the repeated wall hour.
        {
            "segment_id": "seg-a-night",
            "device_id": DEVICE,
            "start": utc(2026, 11, 1, 0),
            "end": utc(2026, 11, 1, 5),
            "source": "gateway",
        },
        # The two records that share the displayed wall time 01:00-02:00.
        {
            "segment_id": "seg-a-dst-first",
            "device_id": DEVICE,
            "start": dst_first,
            "end": dst_first_end,
            "source": "gateway",
            "meta": {"wall_label": "2026-11-01T01:00-02:00", "fold": 0},
        },
        {
            "segment_id": "seg-a-dst-second",
            "device_id": DEVICE,
            "start": dst_second,
            "end": dst_second_end,
            "source": "gateway",
            "meta": {"wall_label": "2026-11-01T01:00-02:00", "fold": 1},
        },
        # Duplicate delivery overlapping seg-a-night by 4h (old system
        # summed this twice; the union must not).
        {
            "segment_id": "seg-a-dup-overlap",
            "device_id": DEVICE,
            "start": utc(2026, 11, 1, 0, 30),
            "end": utc(2026, 11, 1, 4, 30),
            "source": "replay",
        },
        # Day B (2026-11-01 shift window), all EST.
        {
            "segment_id": "seg-b-1",
            "device_id": DEVICE,
            "start": utc(2026, 11, 1, 13),
            "end": utc(2026, 11, 1, 18),
        },
        {
            "segment_id": "seg-b-2",
            "device_id": DEVICE,
            "start": utc(2026, 11, 1, 19),
            "end": utc(2026, 11, 1, 23),
        },
        {
            "segment_id": "seg-b-night-1",
            "device_id": DEVICE,
            "start": utc(2026, 11, 2, 1),
            "end": utc(2026, 11, 2, 5),
        },
        {
            "segment_id": "seg-b-night-2",
            "device_id": DEVICE,
            "start": utc(2026, 11, 2, 6),
            "end": utc(2026, 11, 2, 12),
        },
    ]
    service.add_segments(segments)

    service.add_downtime(
        downtime_id="down-a-postdst",
        device_id=DEVICE,
        start=utc(2026, 11, 1, 7),
        end=utc(2026, 11, 1, 9),
        reason="device stopped after fall-back",
    )

    grid_v1 = service.recompute_full(dates=[DAY_A, DAY_B])
    v1 = service.sign_grid(
        grid_v1.cells,
        signer="day-operator",
        revision_id="rev-baseline",
        note="baseline signed daily report",
    )

    # Later-signed cross-day correction covering both shift days.
    c2 = service.make_correction(
        correction_id="corr-crossday-c2",
        authority_at=utc(2026, 11, 3, 10),
        authority_seq=1,
        revision_id="rev-crossday-c2",
        signer="chief-dispatcher",
        title="later signed correction covering two shift days",
        device_ids=[DEVICE],
        covers=[(DEVICE, DAY_A.isoformat()), (DEVICE, DAY_B.isoformat())],
        operations=[
            {
                "op": "add_observations",
                "intervals": [
                    (utc(2026, 11, 1, 9), utc(2026, 11, 1, 11)),  # A recovered gap
                    (utc(2026, 11, 1, 23), utc(2026, 11, 2, 1)),  # B bridges night
                    (utc(2026, 11, 1, 14), utc(2026, 11, 1, 17)),  # overlaps seg-b-1
                ],
            },
            {
                "op": "add_downtime",
                "intervals": [
                    (utc(2026, 11, 1, 11), utc(2026, 11, 1, 13)),  # A tail stop
                    (utc(2026, 11, 2, 12), utc(2026, 11, 2, 13)),  # B end stop
                ],
            },
        ],
    )
    service.submit_correction(c2)
    grid_v2 = service.recompute_full(dates=[DAY_A, DAY_B])
    v2 = service.sign_grid(
        grid_v2.cells,
        signer="chief-dispatcher",
        revision_id="rev-crossday-c2",
        parent_version_id=v1.version_id,
        note="cross-day correction: both day accounts effective together",
    )
    head_after_v2 = service.store.get_head_version_id()

    # Late-arriving older supplement with an older authoritative time.
    c1 = service.make_correction(
        correction_id="corr-late-older-c1",
        authority_at=utc(2026, 11, 2, 8),
        authority_seq=0,
        revision_id="rev-old-supplement-c1",
        signer="old-clerk",
        title="late older supplement attempting to override corrected records",
        device_ids=[DEVICE],
        covers=[(DEVICE, DAY_A.isoformat()), (DEVICE, DAY_B.isoformat())],
        operations=[
            {
                "op": "void_observation_intervals",
                "intervals": [
                    (utc(2026, 11, 1, 9), utc(2026, 11, 1, 11)),
                    (utc(2026, 11, 1, 23), utc(2026, 11, 2, 1)),
                ],
            },
            {
                "op": "add_downtime",
                "intervals": [
                    (utc(2026, 11, 1, 9), utc(2026, 11, 1, 11)),
                ],
            },
        ],
    )
    intake = service.submit_correction(c1)
    head_after_c1_intake = service.store.get_head_version_id()
    grid_after_late = service.recompute_full(dates=[DAY_A, DAY_B])
    v3 = service.sign_grid(
        grid_after_late.cells,
        signer="chief-dispatcher",
        revision_id="rev-after-late-old",
        parent_version_id=v2.version_id,
        note="recomputed after late older supplement (new signed version)",
    )

    draft_v1 = service.reopen_version(v1.version_id, note="reopen baseline")
    draft_v2 = service.reopen_version(v2.version_id, note="reopen cross-day revision")

    scenario = NarrativeScenario(
        service=service,
        store=store,
        dst_first=dst_first,
        dst_second=dst_second,
        v1=v1,
        v2=v2,
        v3=v3,
        correction_c2=c2,
        correction_c1=c1,
        late_intake=intake,
        draft_v1=draft_v1,
        draft_v2=draft_v2,
        head_after_v2=head_after_v2,
        head_after_c1_intake=head_after_c1_intake,
    )
    scenario.objects = {
        "grid_v1": grid_v1,
        "grid_v2": grid_v2,
        "grid_after_late": grid_after_late,
    }
    return scenario


def _check(name: str, passed: bool, detail: Any = None) -> dict[str, Any]:
    return {"name": name, "passed": bool(passed), "detail": detail}


def run_narrative_acceptance() -> dict[str, Any]:
    """Run all narrative invariants; return ``{"ok": bool, "checks": [...]}``."""
    scenario = build_narrative_service()
    svc = scenario.service
    checks: list[dict[str, Any]] = []

    # 1. DST pair: identical displayed wall hour, disjoint real UTC instants.
    dst_gap = (scenario.dst_second - scenario.dst_first).total_seconds()
    checks.append(
        _check(
            "dst_fallback_pair_disjoint_utc",
            scenario.dst_first == utc(2026, 11, 1, 5)
            and scenario.dst_second == utc(2026, 11, 1, 6)
            and dst_gap == 3600,
            {
                "first_utc": scenario.dst_first.isoformat(),
                "second_utc": scenario.dst_second.isoformat(),
                "gap_seconds": dst_gap,
            },
        )
    )

    # 2. Baseline v1 cell totals match hand computation.
    a1 = scenario.v1.account(DEVICE, DAY_A.isoformat())
    b1 = scenario.v1.account(DEVICE, DAY_B.isoformat())
    for label, cell, expected in (("A", a1, EXPECTED_V1_A), ("B", b1, EXPECTED_V1_B)):
        actual = {
            "window_ms": cell.window_ms,
            "covered_ms": cell.covered_ms,
            "explicit_downtime_ms": cell.explicit_downtime_ms,
            "unobserved_ms": cell.unobserved_ms,
            "duplicated_ms": cell.duplicated_ms,
        }
        checks.append(_check(f"v1_day_{label}_totals", actual == expected, actual))
        checks.append(
            _check(
                f"v1_day_{label}_partitions_sum_to_window",
                cell.covered_ms + cell.explicit_downtime_ms + cell.unobserved_ms == cell.window_ms,
            )
        )

    # DST duplicate wall records: the two real UTC occurrences are disjoint
    # (they touch at 06:00Z) and their union is exactly two hours, even
    # though both display the same wall-clock range.
    from .intervals import Interval, merge_intervals

    dst_union = merge_intervals(
        [
            Interval(scenario.dst_first, scenario.dst_first + timedelta(hours=1)),
            Interval(scenario.dst_second, scenario.dst_second + timedelta(hours=1)),
        ]
    )
    dst_union_hours = sum(iv.duration_seconds for iv in dst_union) / 3600
    checks.append(
        _check(
            "dst_two_wall_records_count_two_real_hours",
            len(dst_union) == 1 and dst_union_hours == 2.0,
            {
                "dst_union_intervals": [iv.to_dict() for iv in dst_union],
                "dst_union_hours": dst_union_hours,
            },
        )
    )
    # The full day-A cell covers the contiguous night block that contains
    # both DST occurrences (00:00Z-07:00Z), proving neither was lost.
    a1_covered = a1.covered_ms
    checks.append(
        _check(
            "dst_pair_inside_covered_night_block",
            a1_covered == EXPECTED_V1_A["covered_ms"],
            {"day_a_covered_ms": a1_covered},
        )
    )

    # Overlapping duplicate delivery is unioned, not summed twice.
    checks.append(
        _check(
            "duplicate_delivery_deduped",
            a1.duplicated_ms == 4 * 3600 * 1000,
            {"duplicated_ms": a1.duplicated_ms},
        )
    )

    # 3. Cross-day correction v2 totals.
    a2 = scenario.v2.account(DEVICE, DAY_A.isoformat())
    b2 = scenario.v2.account(DEVICE, DAY_B.isoformat())
    for label, cell, expected in (("A", a2, EXPECTED_V2_A), ("B", b2, EXPECTED_V2_B)):
        actual = {
            "window_ms": cell.window_ms,
            "covered_ms": cell.covered_ms,
            "explicit_downtime_ms": cell.explicit_downtime_ms,
            "unobserved_ms": cell.unobserved_ms,
        }
        checks.append(_check(f"v2_day_{label}_totals", actual == expected, actual))
        checks.append(
            _check(
                f"v2_day_{label}_partitions_sum_to_window",
                cell.covered_ms + cell.explicit_downtime_ms + cell.unobserved_ms == cell.window_ms,
            )
        )

    # 4. Atomic cross-day publication: both accounts live in one immutable
    #    version/revision and the head flip published exactly that version.
    stored_v2 = svc.get_version(scenario.v2.version_id)
    checks.append(
        _check(
            "crossday_two_accounts_one_version",
            scenario.head_after_v2 == scenario.v2.version_id
            and stored_v2 is not None
            and stored_v2.revision_id == "rev-crossday-c2"
            and stored_v2.account(DEVICE, DAY_A.isoformat()) is not None
            and stored_v2.account(DEVICE, DAY_B.isoformat()) is not None
            and len(stored_v2.accounts) == 2
            and {account.shift_date for account in stored_v2.accounts}
            == {DAY_A.isoformat(), DAY_B.isoformat()},
            {
                "v2_version_id": scenario.v2.version_id,
                "head_after_v2": scenario.head_after_v2,
                "revision_id": scenario.v2.revision_id,
                "account_dates": [a.shift_date for a in scenario.v2.accounts],
            },
        )
    )

    # 5. Late older supplement is flagged stale and submitting it never moves
    #    the published head (the builder signs v3 only after this checkpoint).
    checks.append(
        _check(
            "late_older_supplement_flagged_stale",
            scenario.late_intake.stale_relative_to_head is True,
            {"message": scenario.late_intake.message},
        )
    )
    checks.append(
        _check(
            "head_unchanged_by_late_supplement",
            scenario.head_after_c1_intake == scenario.v2.version_id,
            {"head_after_c1_intake": scenario.head_after_c1_intake},
        )
    )

    # 6. Full recompute after the late doc is cell-identical to signed v2,
    #    and the newly signed v3 has the same grid as v2.
    ok_late, diffs_late = grids_cell_equal(scenario.objects["grid_after_late"].cells, scenario.v2)
    checks.append(
        _check("recompute_after_late_equals_signed_v2", ok_late, diffs_late or "identical")
    )
    ok_v3, diffs_v3 = grids_cell_equal(scenario.v3, scenario.v2)
    checks.append(_check("v3_grid_cell_identical_to_v2", ok_v3, diffs_v3 or "identical"))

    # 7. Signed versions remain independently reopenable.
    draft_a_v1 = scenario.draft_v1.cells[(DEVICE, DAY_A.isoformat())]
    draft_a_v2 = scenario.draft_v2.cells[(DEVICE, DAY_A.isoformat())]
    checks.append(
        _check(
            "reopen_v1_and_v2_independent",
            draft_a_v1.covered_ms == EXPECTED_V1_A["covered_ms"]
            and draft_a_v2.covered_ms == EXPECTED_V2_A["covered_ms"]
            and scenario.draft_v1.draft_id != scenario.draft_v2.draft_id
            and scenario.draft_v1.base_version_id == scenario.v1.version_id
            and scenario.draft_v2.base_version_id == scenario.v2.version_id,
            {"v1_a_covered_ms": draft_a_v1.covered_ms, "v2_a_covered_ms": draft_a_v2.covered_ms},
        )
    )
    re_signed_v1 = svc.sign_draft(
        scenario.draft_v1, signer="reopen-clerk", revision_id="rev-reopen-v1"
    )
    ok_reopen, diffs_reopen = grids_cell_equal(re_signed_v1, scenario.v1)
    checks.append(
        _check("reopened_v1_resigns_cell_identical", ok_reopen, diffs_reopen or "identical")
    )
    # The reopened-and-resigned v1 must not have moved the current head away
    # from the cross-day v2 line unless explicitly published as current...
    # sign_draft publishes by default; the newest signed version becomes head.
    # That is expected: reopening creates a new signed version; historical v2
    # stays readable and its cells are unchanged.
    checks.append(
        _check(
            "historical_v2_still_readable_and_unchanged",
            svc.get_version(scenario.v2.version_id) is not None
            and svc.get_day_account(
                DEVICE, DAY_B.isoformat(), version_id=scenario.v2.version_id
            ).covered_ms
            == EXPECTED_V2_B["covered_ms"],
        )
    )

    ok = all(check["passed"] for check in checks)
    return {"ok": ok, "checks": checks}


def format_acceptance_report(report: dict[str, Any]) -> str:
    lines = ["Daily report narrative acceptance", "=" * 40]
    for check in report["checks"]:
        mark = "PASS" if check["passed"] else "FAIL"
        lines.append(f"[{mark}] {check['name']}")
        if not check["passed"] or check.get("detail") not in (None, "identical"):
            lines.append(f"       detail: {check.get('detail')}")
    lines.append("=" * 40)
    lines.append(
        f"RESULT: {'ALL CHECKS PASSED' if report['ok'] else 'FAILURES PRESENT'} "
        f"({sum(c['passed'] for c in report['checks'])}/{len(report['checks'])})"
    )
    return "\n".join(lines)
