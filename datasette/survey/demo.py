"""Canonical regional-survey scenario used by the demo script and tests.

The scenario is hand-built so every rule in the task statement has a visible
case and hand-checkable numbers:

* Two archives (``arc-1``, ``arc-2``), each delivering the survey frame and
  the official weights.  ``arc-2`` repeats the frame and some ballots, which
  exercises compatible duplicate votes (``p_n1``) and a rejected out-of-range
  value (``p_n4`` value 120).
* ``p_n2`` has a true observation value of exactly ``0``; it must stay in the
  P50/P95 ranking.
* ``p_n3`` has an official weight of exactly ``0``; the ballot is still
  received and counts in headcount coverage, while adding no weighted mass.
* ``p_n6`` is a frame member with no ballot (missing report); its weight moves
  the quantile interval but has no determinate value.
* Supplement ``sup-move`` corrects ``p_move`` from ``south`` to ``east``; the
  v2 issuance retires the south denominator and counts the person once east.
* Supplement ``sup-conflict`` gives ``p_dual`` two mutually incompatible valid
  values in ``east`` (44) and ``west`` (55); both ends publish an explanation
  and withhold definite quantiles in v3.

Releases are issued in three frozen versions: ``v1`` (archives), ``v2``
(+move), ``v3`` (+conflict), so old reports stay auditable.
"""

from __future__ import annotations

from .service import SurveyService

PERIOD_ID = "2026-12"

REGION_LABELS = {
    "north": "华北",
    "south": "华南",
    "east": "华东",
    "west": "华西",
}

# person_id -> (region, official weight).  Re-delivered by both archives.
FRAME: list[dict[str, object]] = [
    {"person_id": "p_n1", "region_id": "north", "weight": 2},
    {"person_id": "p_n2", "region_id": "north", "weight": 3},
    {"person_id": "p_n3", "region_id": "north", "weight": 0},
    {"person_id": "p_n4", "region_id": "north", "weight": 4},
    {"person_id": "p_n5", "region_id": "north", "weight": 5},
    {"person_id": "p_n6", "region_id": "north", "weight": 6},
    {"person_id": "p_s1", "region_id": "south", "weight": 1},
    {"person_id": "p_s2", "region_id": "south", "weight": 1},
    {"person_id": "p_move", "region_id": "south", "weight": 5},
    {"person_id": "p_e1", "region_id": "east", "weight": 2},
    {"person_id": "p_e2", "region_id": "east", "weight": 2},
    {"person_id": "p_dual", "region_id": "east", "weight": 4},
    {"person_id": "p_w1", "region_id": "west", "weight": 3},
    {"person_id": "p_w2", "region_id": "west", "weight": 3},
]

ARC_1_BALLOTS: list[dict[str, object]] = [
    {"ballot_id": "b-n1-a1", "person_id": "p_n1", "region_id": "north", "value": 10, "ordinal": 1},
    {"ballot_id": "b-n2-a1", "person_id": "p_n2", "region_id": "north", "value": 0, "ordinal": 2},
    {"ballot_id": "b-n3-a1", "person_id": "p_n3", "region_id": "north", "value": 80, "ordinal": 3},
    {"ballot_id": "b-n4-a1", "person_id": "p_n4", "region_id": "north", "value": 40, "ordinal": 4},
    {"ballot_id": "b-n5-a1", "person_id": "p_n5", "region_id": "north", "value": 70, "ordinal": 5},
    {"ballot_id": "b-s1-a1", "person_id": "p_s1", "region_id": "south", "value": 50, "ordinal": 6},
    {"ballot_id": "b-s2-a1", "person_id": "p_s2", "region_id": "south", "value": 60, "ordinal": 7},
    {"ballot_id": "b-move-a1", "person_id": "p_move", "region_id": "south", "value": 25, "ordinal": 8},
    {"ballot_id": "b-e1-a1", "person_id": "p_e1", "region_id": "east", "value": 10, "ordinal": 9},
    {"ballot_id": "b-e2-a1", "person_id": "p_e2", "region_id": "east", "value": 90, "ordinal": 10},
    {"ballot_id": "b-w1-a1", "person_id": "p_w1", "region_id": "west", "value": 20, "ordinal": 11},
    {"ballot_id": "b-w2-a1", "person_id": "p_w2", "region_id": "west", "value": 80, "ordinal": 12},
]

ARC_2_BALLOTS: list[dict[str, object]] = [
    # Compatible duplicate of p_n1's archive-1 vote (same pair).
    {"ballot_id": "b-n1-a2", "person_id": "p_n1", "region_id": "north", "value": 10, "ordinal": 1},
    # Duplicate of the true-zero observation.
    {"ballot_id": "b-n2-a2", "person_id": "p_n2", "region_id": "north", "value": 0, "ordinal": 2},
    # Duplicate of the zero-weight respondent's vote.
    {"ballot_id": "b-n3-a2", "person_id": "p_n3", "region_id": "north", "value": 80, "ordinal": 3},
    # Illegal observation outside [0, 100]: rejected, the legal 40 stands.
    {"ballot_id": "b-n4-a2-bad", "person_id": "p_n4", "region_id": "north", "value": 120, "ordinal": 4},
]

MOVE_SUPPLEMENT_BALLOTS: list[dict[str, object]] = [
    {
        "ballot_id": "b-move-fix",
        "person_id": "p_move",
        "region_id": "east",
        "value": 35,
        "ordinal": 1,
        "is_correction": True,
        "note": "补报更正：同一受访者由华南改归华东",
    },
]

CONFLICT_SUPPLEMENT_BALLOTS: list[dict[str, object]] = [
    {"ballot_id": "b-dual-east", "person_id": "p_dual", "region_id": "east", "value": 44, "ordinal": 1},
    {"ballot_id": "b-dual-west", "person_id": "p_dual", "region_id": "west", "value": 55, "ordinal": 2},
]


def build_demo_service(path: str | None = None) -> SurveyService:
    """Build the canonical scenario and issue the v1/v2/v3 frozen releases."""
    service = SurveyService.in_memory() if path is None else SurveyService.at_path(path)
    service.register_region_labels(REGION_LABELS, PERIOD_ID)

    service.add_archive(
        "arc-1",
        period_id=PERIOD_ID,
        seq=1,
        label="第一次归档：调查框与正式权重",
        frame=[dict(row) for row in FRAME],
        ballots=[dict(row) for row in ARC_1_BALLOTS],
    )
    service.add_archive(
        "arc-2",
        period_id=PERIOD_ID,
        seq=2,
        label="第二次归档：调查框与正式权重",
        frame=[dict(row) for row in FRAME],
        ballots=[dict(row) for row in ARC_2_BALLOTS],
    )
    service.issue_release(
        release_id="v1",
        period_id=PERIOD_ID,
        label="归档签发版 v1（两次归档）",
        issued_at="2026-12-01T09:00:00Z",
    )

    service.add_supplement(
        "sup-move",
        period_id=PERIOD_ID,
        seq=3,
        label="补报：p_move 更正到华东",
        ballots=[dict(row) for row in MOVE_SUPPLEMENT_BALLOTS],
    )
    service.issue_release(
        release_id="v2",
        period_id=PERIOD_ID,
        label="补报签发版 v2（地区更正）",
        issued_at="2026-12-05T09:00:00Z",
    )

    service.add_supplement(
        "sup-conflict",
        period_id=PERIOD_ID,
        seq=4,
        label="补报：p_dual 两地相冲有效值",
        ballots=[dict(row) for row in CONFLICT_SUPPLEMENT_BALLOTS],
    )
    service.issue_release(
        release_id="v3",
        period_id=PERIOD_ID,
        label="补报签发版 v3（跨区冲突）",
        issued_at="2026-12-09T09:00:00Z",
    )
    return service
