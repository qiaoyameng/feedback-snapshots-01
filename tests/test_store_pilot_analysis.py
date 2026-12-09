"""Acceptance tests for the store-pilot ticket-cluster randomization feature.

These tests encode the task scenario and every quantitative contract:

* original grouping, per-pair effective results, participating/incomplete pairs;
* exact two-sided randomization p checked against the lottery ticket registry;
* equal pair weights and ``>=`` extremeness (equality included);
* pairs sharing one ticket flip jointly in feasible allocations;
* the naive independent-draw probability is biased and differs;
* the late signed result excludes its pair in the old approved version with a
  clear reason, and the V2 supplement changes only the September window;
* three concurrent draw windows keep their caches isolated;
* streaming district updates stay fast and memory-bounded;
* Datasette HTTP/JSON/HTML surfaces and persisted tables/views work.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from datasette.store_pilot.engine import (
    Choice,
    analyze_window,
    enumerate_space,
)
from datasette.store_pilot.seed import (
    DEMO_TICKETS,
    build_demo_database,
    build_perf_database,
    seed_demo_connection,
)
from datasette.store_pilot.storage import (
    connect_pilot_db,
    init_pilot_db,
    update_district,
)
from datasette.store_pilot.windows import DrawWindow, WindowCache
from store_pilot.engine import analyze_window as top_level_analyze_window
from store_pilot.cli import main as store_pilot_cli_main


@pytest.fixture(scope="module")
def demo_db(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("pilot") / "store_pilot.db"
    build_demo_database(path)
    return path


def test_top_level_import_surface(demo_db):
    assert top_level_analyze_window is analyze_window
    result = top_level_analyze_window(str(demo_db), "W-2026-09", "V-2026-10")
    assert result["counts"]["pairs_participating"] == 6


def test_default_version_opens_published_formal_slice_with_explanation(demo_db):
    result = analyze_window(str(demo_db), "W-2026-09")
    assert result["version"]["version_id"] == "V-2026-09"
    assert result["version"]["is_current"] == 1
    assert result["counts"]["pairs_excluded"] == 1
    assert result["excluded_pairs"][0]["exclusion"]["code"] == "STORE_RESULT_LATE"


def test_demo_v1_september_excludes_late_pair_with_reason(demo_db):
    result = analyze_window(str(demo_db), "W-2026-09", "V-2026-09")
    counts = result["counts"]
    assert counts["pairs_total"] == 6
    assert counts["pairs_participating"] == 5
    assert counts["pairs_excluded"] == 1
    assert result["participating_pair_ids"] == [
        "P-GM-01",
        "P-WJ-01",
        "P-WJ-02",
        "P-ZGC-01",
        "P-ZGC-02",
    ]
    excluded = result["excluded_pairs"]
    assert len(excluded) == 1
    item = excluded[0]
    assert item["pair_id"] == "P-WJ-03"
    assert item["ticket_id"] == "T-WJ-01"
    exclusion = item["exclusion"]
    assert exclusion["code"] == "STORE_RESULT_LATE"
    assert exclusion["store_id"] == "S-WJ-03B"
    assert "2026-10-12" in exclusion["reason"]
    assert "2026-10-08" in exclusion["reason"]
    assert "S-WJ-03B" in exclusion["reason"]

    pair_record = next(p for p in result["pairs"] if p["pair_id"] == "P-WJ-03")
    assert pair_record["included"] is False
    late_store = next(s for s in pair_record["stores"] if s["store_id"] == "S-WJ-03B")
    assert late_store["result_visible_in_version"] is False
    assert late_store["signed_at"] == "2026-10-12T14:30:00"


def test_demo_v2_september_includes_supplemented_pair(demo_db):
    result = analyze_window(str(demo_db), "W-2026-09", "V-2026-10")
    assert result["counts"]["pairs_participating"] == 6
    assert result["counts"]["pairs_excluded"] == 0
    pair = next(p for p in result["pairs"] if p["pair_id"] == "P-WJ-03")
    assert pair["included"] is True
    assert pair["original"]["treatment_store_id"] == "S-WJ-03A"
    assert pair["original"]["control_store_id"] == "S-WJ-03B"
    assert pair["original"]["pair_diff"] == pytest.approx(0.10, abs=1e-9)
    assert result["original_analysis"]["observed_statistic"] == pytest.approx(
        1.10 / 6, abs=1e-9
    )


def test_august_window_identical_across_versions(demo_db):
    v1 = analyze_window(str(demo_db), "W-2026-08", "V-2026-09")
    v2 = analyze_window(str(demo_db), "W-2026-08", "V-2026-10")
    assert v1["original_analysis"]["observed_statistic"] == v2["original_analysis"]["observed_statistic"]
    assert (
        v1["original_analysis"]["randomization"]["two_sided_p_value"]
        == v2["original_analysis"]["randomization"]["two_sided_p_value"]
    )
    assert v1["counts"] == v2["counts"]
    assert v1["actual_execution"]["mean_pair_diff"] == v2["actual_execution"]["mean_pair_diff"]
    assert v1["original_analysis"]["observed_statistic"] == pytest.approx(0.15, abs=1e-9)


def test_ticket_cluster_two_sided_p_matches_hand_computation(demo_db):
    result = analyze_window(str(demo_db), "W-2026-09", "V-2026-10")
    rando = result["original_analysis"]["randomization"]
    assert rando["method"] == "exact_two_sided_ticket_cluster_randomization"
    assert rando["randomization_unit"] == "lottery_ticket"
    assert rando["shared_ticket_pairs_flip_together"] is True
    assert rando["allocation_count"] == 8
    assert rando["extreme_allocation_count"] == 2
    assert rando["two_sided_p_value"] == pytest.approx(0.25, abs=1e-12)
    assert rando["include_equally_extreme"] is True
    assert rando["observed_allocation_ids"] == [
        "T-GM-01-OBS",
        "T-WJ-01-OBS",
        "T-ZGC-01-OBS",
    ]
    extreme_stats = [
        row["statistic"] for row in rando["distribution"] if row["extreme"]
    ]
    assert len(extreme_stats) == 2
    assert abs(extreme_stats[0]) == pytest.approx(abs(result["original_analysis"]["observed_statistic"]))
    assert abs(extreme_stats[1]) == pytest.approx(abs(result["original_analysis"]["observed_statistic"]))


def test_v1_september_p_uses_ticket_joint_flip_over_five_pairs(demo_db):
    result = analyze_window(str(demo_db), "W-2026-09", "V-2026-09")
    rando = result["original_analysis"]["randomization"]
    assert rando["allocation_count"] == 8
    assert rando["extreme_allocation_count"] == 2
    assert rando["two_sided_p_value"] == pytest.approx(0.25)
    assert result["original_analysis"]["observed_statistic"] == pytest.approx(0.20)


def test_naive_independent_draw_is_biased_and_differs(demo_db):
    for window, version, expected_naive in [
        ("W-2026-08", "V-2026-09", 0.03125),
        ("W-2026-09", "V-2026-09", 0.125),
        ("W-2026-09", "V-2026-10", 0.09375),
    ]:
        result = analyze_window(str(demo_db), window, version)
        correct = result["original_analysis"]["randomization"]["two_sided_p_value"]
        naive = result["original_analysis"]["legacy_independent_draw"]["two_sided_p_value"]
        assert naive == pytest.approx(expected_naive, abs=1e-12)
        assert naive != correct
        assert "独立抽签" in result["original_analysis"]["legacy_independent_draw"]["warning"]


def test_equal_pair_weight_not_row_weight(demo_db):
    result = analyze_window(str(demo_db), "W-2026-09", "V-2026-10")
    diffs = {
        item["pair_id"]: item["pair_diff"]
        for item in result["original_analysis"]["pair_differences"]
    }
    assert diffs["P-WJ-01"] == pytest.approx(0.40, abs=1e-9)
    assert diffs["P-WJ-03"] == pytest.approx(0.10, abs=1e-9)
    mean_equal = sum(diffs.values()) / len(diffs)
    assert result["original_analysis"]["observed_statistic"] == pytest.approx(mean_equal)


def test_actual_crossover_section_is_separate_and_version_scoped(demo_db):
    v1 = analyze_window(str(demo_db), "W-2026-09", "V-2026-09")
    v2 = analyze_window(str(demo_db), "W-2026-09", "V-2026-10")
    assert v1["actual_execution"]["reported_separately"] is True
    assert v1["actual_execution"]["valid_pair_count"] == 5
    assert v1["actual_execution"]["mean_pair_diff"] == pytest.approx(0.0, abs=1e-9)
    assert v2["actual_execution"]["valid_pair_count"] == 6
    assert v2["actual_execution"]["mean_pair_diff"] == pytest.approx(0.1 / 6, abs=1e-9)
    crossover_stores = {c["store_id"] for c in v2["actual_execution"]["crossovers"]}
    assert crossover_stores == {"S-WJ-02A", "S-WJ-02B", "S-ZGC-01A", "S-ZGC-01B"}
    p_payload = json.dumps(v2, ensure_ascii=False)
    assert "actual" in p_payload and "randomization" in p_payload


def test_ticket_registry_carries_legal_allocations_and_chances(demo_db):
    result = analyze_window(str(demo_db), "W-2026-09", "V-2026-10")
    registry = {ticket["ticket_id"]: ticket for ticket in result["ticket_registry"]}
    wj = registry["T-WJ-01"]
    assert len(wj["allocations"]) == 2
    observed = [a for a in wj["allocations"] if a["is_observed"]]
    assert len(observed) == 1
    assert observed[0]["allocation_id"] == "T-WJ-01-OBS"
    assert all(a["original_chance"] == 0.5 for a in wj["allocations"])
    assert observed[0]["assignment"] == {
        "P-WJ-01": "A",
        "P-WJ-02": "A",
        "P-WJ-03": "A",
    }


def test_enumeration_includes_equally_extreme_and_weights_chances():
    groups = [
        [
            Choice("obs", 0.5, {"p": 0.5}, is_observed=True),
            Choice("mid", 0.3, {"p": 0.1}),
            Choice("mirror", 0.2, {"p": -0.5}),
        ]
    ]
    outcome = enumerate_space(
        groups, 1, 0.5, observed_choice_ids=["obs"]
    )
    assert outcome.allocation_count == 3
    assert outcome.extreme_allocation_count == 2
    assert outcome.p_value_two_sided == pytest.approx(0.7)
    assert outcome.weighted is True


def test_weighted_ticket_space_normalizes_per_ticket():
    groups = [
        [Choice("a", 9.0, {"p": 0.4}, is_observed=True), Choice("b", 1.0, {"p": -0.4})],
        [Choice("c", 0.5, {"q": 0.2}, is_observed=True), Choice("d", 0.5, {"q": -0.2})],
    ]
    outcome = enumerate_space(
        groups, 2, 0.3, observed_choice_ids=["a", "c"]
    )
    # T_obs = (0.4 + 0.2) / 2 = 0.3. Combos with |numerator| >= 0.6:
    # a+c numerator 0.6 (weight .9*.5=.45), b+d -0.6 (.1*.5=.05).
    assert outcome.p_value_two_sided == pytest.approx(0.5)
    assert outcome.extreme_allocation_count == 2
    assert outcome.allocation_count == 4


def test_three_concurrent_draw_windows_have_isolated_caches(demo_db):
    scopes = [
        ("W-2026-08", "V-2026-09", 0.15),
        ("W-2026-09", "V-2026-09", 0.20),
        ("W-2026-09", "V-2026-10", 1.10 / 6),
    ]
    windows = [
        DrawWindow(str(demo_db), window, version) for window, version, _ in scopes
    ]
    assert len({id(w.cache) for w in windows}) == 3

    barrier = threading.Barrier(3)

    def run(window):
        barrier.wait()
        first = window.analyze()
        second = window.analyze()  # served from the private cache
        return first, second, window.cache

    with ThreadPoolExecutor(max_workers=3) as pool:
        outcomes = list(pool.map(run, windows))

    for scope, (first, second, cache) in zip(scopes, outcomes):
        window_id, version_id, expected_t = scope
        assert first["original_analysis"]["observed_statistic"] == pytest.approx(
            expected_t, abs=1e-9
        )
        assert second is first
        assert len(cache) == 1
        assert cache.keys() == [f"analysis:{version_id}:{window_id}"]

    # A sentinel in one window's cache must never be read by another window.
    windows[0].cache.set("analysis:sentinel", "POISON")
    assert windows[1].cache.get("analysis:sentinel") is None
    fresh = windows[1].analyze()
    assert isinstance(fresh, dict) and fresh["ok"] is True


def test_window_cache_namespace_keys_do_not_cross():
    cache_a = WindowCache(namespace="draw-window:W-A:V1")
    cache_b = WindowCache(namespace="draw-window:W-B:V1")
    cache_a.set("k", {"value": "A"})
    assert cache_b.get("k") is None
    assert cache_a.get("k") == {"value": "A"}
    assert all(key.startswith("draw-window:W-A:V1\x1f") for key in cache_a.raw_keys())


def test_persisted_tables_and_views_explain_exclusion(demo_db):
    conn = sqlite3.connect(demo_db)
    try:
        runs = conn.execute(
            "SELECT version_id, window_id, pairs_participating, pairs_excluded, "
            "p_value_two_sided, legacy_independent_p FROM pilot_analysis_runs ORDER BY 1,2"
        ).fetchall()
        assert len(runs) == 4
        v1_sep = next(row for row in runs if row[0] == "V-2026-09" and row[1] == "W-2026-09")
        assert v1_sep[2] == 5 and v1_sep[3] == 1
        assert v1_sep[4] == pytest.approx(0.25)
        assert v1_sep[5] == pytest.approx(0.125)

        incomplete = conn.execute(
            "SELECT pair_id, reason_code, reason FROM v_pilot_incomplete_pairs "
            "WHERE version_id='V-2026-09' AND window_id='W-2026-09'"
        ).fetchall()
        assert len(incomplete) == 1
        assert incomplete[0][0] == "P-WJ-03"
        assert incomplete[0][1] == "STORE_RESULT_LATE"
        assert "S-WJ-03B" in incomplete[0][2]

        summary = conn.execute("SELECT COUNT(*) FROM v_pilot_main_summary").fetchone()[0]
        assert summary == 4
        effective = conn.execute(
            "SELECT COUNT(*) FROM v_pilot_pair_effective_results"
        ).fetchone()[0]
        assert effective == 24
    finally:
        conn.close()


def test_incremental_district_update_matches_scope_and_bounds_memory(tmp_path):
    db_path = tmp_path / "perf_small.db"
    build_perf_database(
        db_path, n_rows=2400, n_districts=3, stores_per_district=8
    )
    conn = connect_pilot_db(db_path)
    try:
        before_d02 = conn.execute(
            "SELECT n_obs, n_passed, pass_rate FROM pilot_store_window_agg "
            "WHERE store_id='S02-01A'"
        ).fetchone()
        assert before_d02 is not None
    finally:
        conn.close()

    def d01_full_pass_rows():
        for pair_index in range(1, 5):
            pair_id = f"P01-{pair_index:02d}"
            for slot in ("A", "B"):
                store_id = f"S01-{pair_index:02d}{slot}"
                for row_index in range(100):
                    yield (
                        "W-PERF",
                        "D01",
                        pair_id,
                        store_id,
                        f"2026-11-{(row_index % 28) + 1:02d}T12:00:00",
                        1,
                    )

    tracemalloc.start()
    report = update_district(db_path, "D01", observations=d01_full_pass_rows(), batch_size=2000)
    current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert report.mode == "district_incremental"
    assert report.rows_written == 800
    assert report.aggregates_refreshed == 8
    assert peak < 96 * 1024 * 1024

    conn = sqlite3.connect(db_path)
    try:
        d01 = conn.execute(
            "SELECT store_id, n_obs, n_passed, pass_rate FROM pilot_store_window_agg "
            "WHERE district_id='D01' ORDER BY store_id"
        ).fetchall()
        assert len(d01) == 8
        assert all(row[1] == 100 and row[2] == 100 and row[3] == 1.0 for row in d01)
        d02 = conn.execute(
            "SELECT n_obs, n_passed, pass_rate FROM pilot_store_window_agg "
            "WHERE store_id='S02-01A'"
        ).fetchone()
        assert tuple(d02) == tuple(before_d02)
        total_obs = conn.execute("SELECT COUNT(*) FROM pilot_observations").fetchone()[0]
        assert total_obs == 2400 - 800 + 800
    finally:
        conn.close()


def test_init_db_is_idempotent(tmp_path):
    db_path = tmp_path / "fresh.db"
    init_pilot_db(db_path)
    init_pilot_db(db_path)
    conn = sqlite3.connect(db_path)
    try:
        names = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'pilot_%'"
            )
        }
        assert "pilot_versions" in names
        assert "pilot_observations" in names
    finally:
        conn.close()


def test_seed_connection_helper_on_fresh_file(tmp_path):
    db_path = tmp_path / "seed.db"
    init_pilot_db(db_path)
    conn = connect_pilot_db(db_path)
    try:
        seed_demo_connection(conn)
        conn.commit()
        assert conn.execute("SELECT COUNT(*) FROM pilot_pairs").fetchone()[0] == 6
        assert conn.execute("SELECT COUNT(*) FROM pilot_ticket_allocations").fetchone()[0] == 6
        assert conn.execute("SELECT COUNT(*) FROM pilot_observations").fetchone()[0] == 480
    finally:
        conn.close()


async def test_datasette_plugin_http_json_and_html(demo_db):
    from datasette.app import Datasette

    ds = Datasette(files=[str(demo_db)])
    await ds.invoke_startup()
    try:
        response = await ds.client.get(
            "/-/store-pilot/analyze?window=W-2026-09&version=V-2026-09"
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["ok"] is True
        assert payload["counts"]["pairs_participating"] == 5
        assert payload["original_analysis"]["randomization"]["two_sided_p_value"] == 0.25

        html_response = await ds.client.get(
            "/-/store-pilot/?window=W-2026-09&version=V-2026-09"
        )
        assert html_response.status_code == 200
        assert "门店试点" in html_response.text
        assert "STORE_RESULT_LATE" in html_response.text
        assert "S-WJ-03B" in html_response.text
        assert "p = 0.2500" in html_response.text

        alias = await ds.client.get("/-/pilot/health")
        assert alias.status_code == 200
        assert alias.json()["databases"][0]["name"] == "store_pilot"

        missing = await ds.client.get("/-/store-pilot/nope")
        assert missing.status_code == 404

        versions = await ds.client.get("/-/store-pilot/versions")
        assert versions.status_code == 200
        assert len(versions.json()["versions"]) == 2
    finally:
        ds.close()


async def test_datasette_plugin_auto_discovers_pilot_db(tmp_path):
    from datasette.app import Datasette

    db_path = tmp_path / "custom_name.db"
    build_demo_database(db_path)
    ds = Datasette(files=[str(db_path)])
    await ds.invoke_startup()
    try:
        response = await ds.client.get("/-/store-pilot/analyze?window=W-2026-08")
        assert response.status_code == 200
        assert response.json()["database_path"].endswith("custom_name.db")
    finally:
        ds.close()


def test_cli_analyze_prints_summary(capsys, demo_db):
    rc = store_pilot_cli_main(
        ["analyze", str(demo_db), "-w", "W-2026-09", "-v", "V-2026-09"]
    )
    captured = capsys.readouterr()
    assert rc == 0
    assert "p = 0.250000" in captured.out
    assert "STORE_RESULT_LATE" in captured.out
    assert "P-WJ-03" in captured.out


def test_demo_ticket_topology_matches_shared_ticket_story():
    ticket_ids = [ticket[0] for ticket in DEMO_TICKETS]
    assert ticket_ids == ["T-WJ-01", "T-ZGC-01", "T-GM-01"]
    shared = next(ticket for ticket in DEMO_TICKETS if ticket[0] == "T-WJ-01")
    assert len(shared[4]) == 3
