"""Tests for the versioned regional survey reporting subsystem.

Covers the contract from GSB1109-PERSONAL-62961:

* coverage denominators keep the whole survey frame (non-respondents included);
* true value 0 and official weight 0 are valid receipts with distinct roles;
* weighted nearest-rank P50/P95 over confirmed observations, domain [0, 100];
* missing weights widen the quantile interval without inventing values;
* duplicate/parallel ballots collapse to one compatible pair per person;
* explicit corrections move a person between regions with old denominator
  retiring and the new region counting once;
* cross-region conflicting valid values withhold definite quantiles at every
  end and carry true-ballot explanations;
* releases are immutable snapshots; pagination, summaries and CSV export
  all pin the same release;
* the Datasette plugin serves JSON/HTML/CSV and auto-discovers a file-backed
  survey database (the ``datasette serve survey.db`` entry point).
"""

from __future__ import annotations

import json

import pytest
import pytest_asyncio

from datasette.app import Datasette
from datasette.survey import (
    Ballot,
    FrameRow,
    SurveyService,
    build_demo_service,
    build_release_computation,
    resolve_person,
    weighted_nearest_rank,
)
from datasette.survey.demo import PERIOD_ID


# ---------------------------------------------------------------------------
# Quantile primitives
# ---------------------------------------------------------------------------


def test_weighted_nearest_rank_basic_and_zero_values():
    observations = [(10, 1), (20, 1), (30, 1), (40, 1)]
    assert weighted_nearest_rank(observations, 0.5) == 20
    assert weighted_nearest_rank(observations, 0.95) == 40


def test_weighted_nearest_rank_includes_true_zero_at_rank_front():
    # Total weight 14; P50 target 7 crosses inside the value-40 block.
    observations = [(0, 3), (10, 2), (40, 4), (70, 5), (80, 0)]
    assert weighted_nearest_rank(observations, 0.5) == 40
    # Without the zero-value block the rank shifts to 70.
    assert weighted_nearest_rank([(10, 2), (40, 4), (70, 5)], 0.5) == 40


def test_weight_zero_ballot_counts_nowhere_in_weighted_rank():
    # A zero-weight observation at the top never crosses a rank target.
    assert weighted_nearest_rank([(10, 2), (40, 4), (70, 5), (80, 0)], 0.95) == 70
    assert weighted_nearest_rank([(80, 0)], 0.5) is None


def test_weighted_nearest_rank_uses_weights_not_counts():
    # One heavy observation at 10 dominates the median.
    assert weighted_nearest_rank([(10, 9), (90, 1)], 0.5) == 10
    assert weighted_nearest_rank([(10, 9), (90, 1)], 0.95) == 90


def test_illegal_values_rejected_by_validator():
    from datasette.survey.quantile import is_legal_value

    assert is_legal_value(0) and is_legal_value(100) and is_legal_value(42.5)
    assert not is_legal_value(-0.1)
    assert not is_legal_value(100.01)
    assert not is_legal_value("40")  # type: ignore[arg-type]
    assert not is_legal_value(True)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Engine reconciliation on small synthetic cases
# ---------------------------------------------------------------------------


def _frame(person_id, region, weight, batch="arc", seq=1):
    return FrameRow(person_id=person_id, region_id=region, weight=weight, batch_id=batch, batch_seq=seq)


def _ballot(ballot_id, person_id, region, value, *, seq=1, ordinal=0, correction=False, batch="arc"):
    return Ballot(
        ballot_id=ballot_id,
        person_id=person_id,
        region_id=region,
        value=value,
        batch_id=batch,
        batch_seq=seq,
        ordinal=ordinal,
        is_correction=correction,
    )


def test_missing_person_stays_in_frame_denominator():
    computation = build_release_computation(
        [_frame("p1", "rA", 2), _frame("p2", "rA", 3)],
        [_ballot("b1", "p1", "rA", 50)],
    )
    report = computation["regions"]["rA"]
    assert report["frame_count"] == 2
    assert report["confirmed_count"] == 1
    assert report["missing_count"] == 1
    assert report["headcount_coverage"] == pytest.approx(0.5)
    assert report["weight_coverage"] == pytest.approx(2 / 5)
    assert report["p50"] == 50 and report["p95"] == 50


def test_duplicate_compatible_ballots_adopt_one_pair():
    resolution = resolve_person(
        "p1",
        [_frame("p1", "rA", 2)],
        [
            _ballot("b1", "p1", "rA", 40, seq=1, ordinal=1),
            _ballot("b2", "p1", "rA", 40, seq=2, ordinal=1, batch="arc2"),
        ],
    )
    assert resolution.status == "confirmed"
    assert resolution.value == 40
    assert resolution.effective_region == "rA"
    assert len(resolution.legal_ballots) == 2


def test_same_region_different_values_conflict():
    resolution = resolve_person(
        "p1",
        [_frame("p1", "rA", 2)],
        [
            _ballot("b1", "p1", "rA", 40),
            _ballot("b2", "p1", "rA", 70, seq=2),
        ],
    )
    assert resolution.status == "conflict"
    assert resolution.value is None
    assert resolution.conflict_regions == ["rA"]
    assert "b1" in resolution.explanation_zh and "b2" in resolution.explanation_zh


def test_cross_region_conflict_blocks_both_region_reports():
    computation = build_release_computation(
        [_frame("p1", "rA", 4)],
        [
            _ballot("bA", "p1", "rA", 44),
            _ballot("bB", "p1", "rB", 55, seq=2, batch="sup"),
        ],
    )
    assert computation["conflicts"][0]["regions"] == ["rA", "rB"]
    assert computation["regions"]["rA"]["quantile_status"] == "conflict"
    assert computation["regions"]["rB"]["quantile_status"] == "conflict"
    assert computation["regions"]["rA"]["p50"] is None
    assert computation["regions"]["rB"]["p95"] is None
    for region_id in ("rA", "rB"):
        explanation = computation["regions"][region_id]["conflicts"][0]["explanation_zh"]
        assert "bA" in explanation and "bB" in explanation


def test_explicit_correction_moves_attribution_and_weights():
    resolution = resolve_person(
        "p1",
        [_frame("p1", "old", 5)],
        [
            _ballot("b-old", "p1", "old", 25),
            _ballot("b-fix", "p1", "new", 35, seq=3, batch="sup", correction=True),
        ],
    )
    assert resolution.status == "confirmed"
    assert resolution.effective_region == "new"
    assert resolution.value == 35
    assert resolution.moved_from_region == "old"
    assert "old" in resolution.explanation_zh and "new" in resolution.explanation_zh


def test_out_of_range_ballot_rejected_but_legal_ballot_stands():
    resolution = resolve_person(
        "p1",
        [_frame("p1", "rA", 2)],
        [
            _ballot("b-ok", "p1", "rA", 40),
            _ballot("b-bad", "p1", "rA", 120, seq=2),
        ],
    )
    assert resolution.status == "confirmed"
    assert resolution.value == 40
    assert len(resolution.rejected) == 1
    assert "outside legal range" in resolution.rejected[0].reason


def test_missing_interval_bounds_use_legal_extremes_and_weights():
    computation = build_release_computation(
        [_frame("p1", "rA", 1), _frame("p2", "rA", 1), _frame("p3", "rA", 6)],
        [
            _ballot("b1", "p1", "rA", 10),
            _ballot("b2", "p2", "rA", 40),
        ],
    )
    interval = computation["regions"]["rA"]["quantile_interval"]
    # Confirmed weights total 2; missing weight 6 dominates the rank targets.
    assert interval["p50"][0] == 0
    assert interval["p50"][1] == 100


# ---------------------------------------------------------------------------
# Canonical scenario end-to-end contract
# ---------------------------------------------------------------------------


@pytest.fixture
def demo():
    service = build_demo_service()
    yield service
    service.close()


def test_canonical_v1_period_level_quantile(demo):
    period_quantile = demo.get_release("v1")["period_quantile"]
    assert period_quantile["quantile_status"] == "ok"
    assert period_quantile["p50"] == 40
    assert period_quantile["p95"] == 90
    assert period_quantile["quantile_interval"]["p50"] == [25, 60]
    assert period_quantile["quantile_interval"]["p95"] == [80, 100]


def test_canonical_v1_north_zero_and_coverage_numbers(demo):
    north = demo.get_release("v1")["regions"]["north"]
    assert north["frame_count"] == 6
    assert north["frame_weight"] == 20
    assert north["confirmed_count"] == 5
    assert north["covered_weight"] == 14
    assert north["headcount_coverage"] == pytest.approx(5 / 6)
    assert north["weight_coverage"] == pytest.approx(0.7)
    assert north["p50"] == 40
    assert north["p95"] == 70
    assert north["quantile_interval"]["p50"] == [10, 70]
    assert north["quantile_interval"]["p95"] == [70, 100]
    assert north["missing_count"] == 1 and north["missing_weight"] == 6
    assert north["rejected_ballot_count"] == 1


def test_canonical_zero_cases_are_distinct_and_received(demo):
    page = demo.observations_page("v1", "north", page=1, page_size=20)
    by_person = {row["person_id"]: row for row in page["rows"]}
    assert by_person["p_n2"]["value"] == 0 and by_person["p_n2"]["status"] == "confirmed"
    assert by_person["p_n3"]["weight"] == 0 and by_person["p_n3"]["status"] == "confirmed"
    assert by_person["p_n6"]["status"] == "missing" and by_person["p_n6"]["value"] is None


def test_canonical_two_archives_and_duplicate_deduplication(demo):
    frame_rows = demo.store.load_frame(PERIOD_ID)
    assert len(frame_rows) == 28  # 14 frame rows delivered by each archive
    snapshot = demo.store.all_release_persons("v1")
    assert len(snapshot) == 14
    assert len({row["person_id"] for row in snapshot}) == 14
    p_n1 = [row for row in snapshot if row["person_id"] == "p_n1"]
    assert len(p_n1) == 1 and p_n1[0]["value"] == 10


def test_canonical_v2_move_retires_old_denominator_and_counts_once(demo):
    v2 = demo.get_release("v2")
    south = v2["regions"]["south"]
    east = v2["regions"]["east"]
    assert south["frame_count"] == 2 and south["frame_weight"] == 2
    assert south["p50"] == 50 and south["p95"] == 60
    assert east["frame_count"] == 4 and east["frame_weight"] == 13
    assert east["confirmed_count"] == 3 and east["covered_weight"] == 9
    move_rows = [row for row in demo.store.all_release_persons("v2") if row["person_id"] == "p_move"]
    assert len(move_rows) == 1 and move_rows[0]["region_id"] == "east" and move_rows[0]["value"] == 35
    assert v2["moves"][0]["from_region_id"] == "south"
    assert v2["moves"][0]["to_region_id"] == "east"


def test_canonical_v1_old_attribution_and_quantile_remain_auditable(demo):
    v1_south = demo.region_report("v1", "south")["region"]
    assert v1_south["frame_count"] == 3
    assert v1_south["p50"] == 25 and v1_south["p95"] == 60
    old_rows = demo.store.all_release_persons("v1", "south")
    old_move = [row for row in old_rows if row["person_id"] == "p_move"]
    assert len(old_move) == 1 and old_move[0]["region_id"] == "south" and old_move[0]["value"] == 25


def test_canonical_v3_conflict_withholds_at_both_ends(demo):
    v3 = demo.get_release("v3")
    assert [c["person_id"] for c in v3["conflicts"]] == ["p_dual"]
    assert v3["conflicts"][0]["regions"] == ["east", "west"]
    for region_id in ("east", "west"):
        region = v3["regions"][region_id]
        assert region["quantile_status"] == "conflict"
        assert region["p50"] is None and region["p95"] is None
        explanation = region["conflicts"][0]["explanation_zh"]
        assert "b-dual-east" in explanation and "b-dual-west" in explanation
        assert "44" in explanation and "55" in explanation
    assert v3["regions"]["north"]["quantile_status"] == "ok"
    assert v3["regions"]["north"]["p50"] == 40
    assert v3["regions"]["south"]["p50"] == 50


def test_old_release_unaffected_by_later_conflict(demo):
    v2_west = demo.region_report("v2", "west")["region"]
    assert v2_west["quantile_status"] == "ok" and v2_west["p50"] == 20 and v2_west["p95"] == 80
    v1_before = json.dumps(demo.get_release("v1")["regions"], sort_keys=True)
    demo.add_supplement(
        "sup-late",
        period_id=PERIOD_ID,
        seq=9,
        label="late unrelated supplement",
        ballots=[_ballot("b-late", "p_n1", "north", 11, seq=9, batch="sup-late")],
    )
    demo.issue_release(release_id="v4", period_id=PERIOD_ID, label="v4")
    v1_after = json.dumps(demo.get_release("v1")["regions"], sort_keys=True)
    assert v1_before == v1_after


def test_region_supplement_leaves_unrelated_region_unchanged_in_new_release(demo):
    before_v3_west = demo.get_release("v3")["regions"]["west"]
    demo.add_supplement(
        "sup-north-only",
        period_id=PERIOD_ID,
        seq=5,
        label="north-only supplement",
        ballots=[_ballot("b-north-new", "p_n1", "north", 12, seq=5, batch="sup-north-only")],
    )
    demo.issue_release(release_id="v4", period_id=PERIOD_ID, label="north update")
    after_v4_west = demo.get_release("v4")["regions"]["west"]
    assert after_v4_west["p50"] == before_v3_west["p50"]
    assert after_v4_west["p95"] == before_v3_west["p95"]
    assert after_v4_west["frame_count"] == before_v3_west["frame_count"]


# ---------------------------------------------------------------------------
# Pagination and export pinning
# ---------------------------------------------------------------------------


def test_pagination_pages_stay_pinned_to_release(demo):
    page1 = demo.observations_page("v1", "north", page=1, page_size=5)
    page2 = demo.observations_page("v1", "north", page=2, page_size=5)
    assert page1["total"] == 6 and len(page1["rows"]) == 5
    assert len(page2["rows"]) == 1 and page2["rows"][0]["person_id"] == "p_n6"
    assert page1["release_id"] == "v1" and page2["release_id"] == "v1"
    assert page1["next_page"] == 2 and page2["next_page"] is None
    assert page2["previous_page"] == 1


def test_pagination_status_filter(demo):
    missing = demo.observations_page("v1", "north", status="missing", page_size=50)
    assert [row["person_id"] for row in missing["rows"]] == ["p_n6"]
    confirmed = demo.observations_page("v1", "north", status="confirmed", page_size=50)
    assert confirmed["total"] == 5


def test_csv_exports_match_pinned_versions(demo):
    v2_south = demo.export_observations_csv("v2", "south")
    v1_south = demo.export_observations_csv("v1", "south")
    assert "p_s1" in v2_south and "p_s2" in v2_south and "p_move" not in v2_south
    assert "p_move" in v1_south
    summary_v3 = demo.export_summary_csv("v3")
    lines = summary_v3.splitlines()
    assert lines[0].startswith("release_id,version,region_id")
    assert len(lines) == 5  # header + 4 regions
    west_row = next(line for line in lines[1:] if ",west," in line)
    assert west_row.split(",")[14] == "conflict"
    assert west_row.split(",")[15] == ""  # withheld P50


def test_idempotent_release_key_returns_same_release(demo, tmp_path):
    service = SurveyService.at_path(str(tmp_path / "idem.db"))
    service.add_archive(
        "arc",
        seq=1,
        frame=[_frame("p1", "rA", 1)],
        ballots=[_ballot("b1", "p1", "rA", 10)],
    )
    first = service.issue_release(idempotency_key="key-1", label="first")
    second = service.issue_release(idempotency_key="key-1", label="second")
    assert first["release_id"] == second["release_id"]
    assert service.list_releases()[-1]["version"] == 1
    service.close()


# ---------------------------------------------------------------------------
# File persistence and HTTP plugin
# ---------------------------------------------------------------------------


def test_file_store_round_trip(tmp_path):
    db_path = tmp_path / "survey.db"
    service = build_demo_service(str(db_path))
    service.close()
    reopened = SurveyService.at_path(str(db_path))
    try:
        assert [item["release_id"] for item in reopened.list_releases(PERIOD_ID)] == ["v1", "v2", "v3"]
        assert reopened.region_report("v3", "west")["region"]["quantile_status"] == "conflict"
        assert reopened.export_summary_csv("v1").count("north") >= 1
    finally:
        reopened.close()


@pytest_asyncio.fixture
async def survey_ds():
    ds = Datasette()
    await ds.invoke_startup()
    service = build_demo_service()
    ds._gsb_survey_service = service  # type: ignore[attr-defined]
    try:
        yield ds
    finally:
        service.close()
        ds.close()


async def test_http_json_index_and_release(survey_ds):
    response = await survey_ds.client.get("/-/survey.json")
    assert response.status_code == 200
    body = response.json()
    assert [item["release_id"] for item in body["releases"]] == ["v1", "v2", "v3"]
    assert body["latest"]["release_id"] == "v3"

    response = await survey_ds.client.get("/-/survey/releases/v1.json")
    assert response.status_code == 200
    assert response.json()["release"]["regions"]["north"]["p50"] == 40


async def test_http_region_conflict_json_and_html(survey_ds):
    response = await survey_ds.client.get("/-/survey/releases/v3/regions/west.json")
    assert response.status_code == 200
    body = response.json()
    assert body["region"]["quantile_status"] == "conflict"
    assert body["region"]["p50"] is None
    assert body["observations"]["total"] == 2  # west frame members only

    response = await survey_ds.client.get("/-/survey/releases/v3/regions/east")
    assert response.status_code == 200
    assert "b-dual-west" in response.text
    assert "冲突" in response.text


async def test_http_release_html_renders_all_regions(survey_ds):
    response = await survey_ds.client.get("/-/survey/releases/v2")
    assert response.status_code == 200
    assert "签发版" in response.text
    assert "p_move" in response.text  # move panel evidence
    assert "south" in response.text and "east" in response.text


async def test_http_pagination_and_csv_routes(survey_ds):
    response = await survey_ds.client.get(
        "/-/survey/releases/v1/regions/north/observations.json?page=2&page_size=5"
    )
    assert response.status_code == 200
    body = response.json()
    assert body["page"] == 2 and body["total"] == 6 and len(body["rows"]) == 1

    response = await survey_ds.client.get(
        "/-/survey/releases/v1/regions/north/observations.json?page_size=5&status=missing"
    )
    assert [row["person_id"] for row in response.json()["rows"]] == ["p_n6"]

    response = await survey_ds.client.get("/-/survey/releases/v1/regions/south/observations.csv")
    assert response.status_code == 200
    assert "text/csv" in response.headers["content-type"]
    assert "p_move" in response.text

    response = await survey_ds.client.get("/-/survey/releases/v3/report.csv")
    assert response.status_code == 200
    assert response.text.splitlines()[0].startswith("release_id,version,region_id")


async def test_http_unknown_release_returns_404_json(survey_ds):
    response = await survey_ds.client.get("/-/survey/releases/nope.json")
    assert response.status_code == 404
    assert response.json()["ok"] is False


async def test_http_board_html(survey_ds):
    response = await survey_ds.client.get("/-/survey")
    assert response.status_code == 200
    assert "地区调查" in response.text
    assert "/-/survey/releases/v1" in response.text


async def test_http_accept_header_negotiates_json_on_html_route(survey_ds):
    response = await survey_ds.client.get(
        "/-/survey/releases/v2", headers={"Accept": "application/json"}
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["release"]["release_id"] == "v2"

    response = await survey_ds.client.get(
        "/-/survey/releases/v3/regions/west", headers={"Accept": "application/json"}
    )
    assert response.status_code == 200
    assert response.json()["region"]["quantile_status"] == "conflict"


async def test_http_auto_discovers_file_database_like_datasette_serve(tmp_path):
    """Simulate ``datasette serve demos/survey/survey.db`` with no injected service."""
    db_path = tmp_path / "survey.db"
    service = build_demo_service(str(db_path))
    service.close()

    ds = Datasette(files=[str(db_path)])
    await ds.invoke_startup()
    try:
        assert any(getattr(db, "path", None) == str(db_path) for db in ds.databases.values())
        response = await ds.client.get("/-/survey.json")
        assert response.status_code == 200
        body = response.json()
        assert [item["release_id"] for item in body["releases"]] == ["v1", "v2", "v3"]
        response = await ds.client.get("/-/survey/releases/v3/regions/west.json")
        assert response.status_code == 200
        assert response.json()["region"]["quantile_status"] == "conflict"
    finally:
        ds.close()
