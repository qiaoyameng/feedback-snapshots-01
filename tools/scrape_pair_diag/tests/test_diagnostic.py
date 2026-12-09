"""Tests for the sealed scrape replay diagnostic.

Run from the repository root:
    PYTHONPATH=tools .venv/bin/python -m pytest -q tools/scrape_pair_diag/tests
"""

import io
import json
import os
import sys
import tarfile

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
TOOLS = os.path.join(ROOT, "tools")
for path in (ROOT, TOOLS):
    if path not in sys.path:
        sys.path.insert(0, path)

from scrape_pair_diag.analyze import analyze_station  # noqa: E402
from scrape_pair_diag.capture import CaptureError, load_capture  # noqa: E402
from scrape_pair_diag.fixtures.build_fixtures import build  # noqa: E402
from scrape_pair_diag.matching import enumerate_optimal, pearson  # noqa: E402
from scrape_pair_diag.model import Observation  # noqa: E402
from scrape_pair_diag.report import analyze_capture, report_digest  # noqa: E402


def obs(source, station, receipt, value, ts_ms):
    return Observation(
        source=source, station=station, receipt=receipt,
        metric="device_temperature_celsius" if source == "temperature" else "item_return_rate",
        value=value, value_text=repr(value), timestamp_ms=ts_ms,
        labels=(("station", station), ("receipt", receipt)),
        source_path="test.prom", line_no=0,
    )


def station_of(report, name):
    for s in report["stations"]:
        if s["station"] == name:
            return s
    raise KeyError(name)


@pytest.fixture(scope="module")
def sealed(tmp_path_factory):
    outdir = str(tmp_path_factory.mktemp("sealed"))
    return build(outdir)


@pytest.fixture(scope="module")
def reference(sealed):
    with open(sealed["json"], encoding="utf-8") as fh:
        return json.load(fh)


def test_worked_example_pair_count_and_ambiguity(reference):
    eq = station_of(reference, "equivalence")
    assert eq["valid_pair_count"] == 3
    assert eq["total_deviation_s"] == 3.0
    assert eq["candidate_count"] == 2
    assert eq["ambiguous"] is True
    assert eq["significant_ambiguity"] is True
    correlations = {c["correlation"] for c in eq["candidates"]}
    assert len(correlations) == 2, "the two compliant candidates must differ"
    # Two full witness tables are attached, one per candidate.
    for cand in eq["candidates"]:
        assert len(cand["detail"]) == 3
        assert cand["witness"]["count"] == 3
    retests = eq["independent_retests"]
    assert len(retests) == 1
    assert retests[0]["source"] == "temperature"
    assert retests[0]["measurement_time_s"] == 10.0
    roles = {o["receipt"]: o["used_by_candidates"] for o in retests[0]["observations"]}
    assert roles == {"T-A10": [0], "T-B10": [1]}


def test_two_point_window_keeps_both_observations(reference):
    tp = station_of(reference, "two_point")
    assert tp["valid_pair_count"] == 2
    receipts = {(p["temperature_receipt"], p["return_receipt"])
                for p in tp["genuine"]["detail"]}
    assert receipts == {("P-T10", "P-R11"), ("P-T12", "P-R13")}
    # Every candidate at this station reaches exactly this 2-pair / 2.0 s point.
    for cand in tp["candidates"]:
        assert cand["witness"]["count"] == 2
        assert cand["witness"]["total_deviation_s"] == 2.0


def test_two_point_scenario_in_isolation():
    temps = [obs("temperature", "S", "T10", 20.0, 10000),
             obs("temperature", "S", "T12", 24.0, 12000)]
    rrs = [obs("return_rate", "S", "R11", 50.0, 11000),
           obs("return_rate", "S", "R13", 60.0, 13000)]
    diag = analyze_station("S", temps, rrs, 1.0)
    assert diag.valid_pair_count == 2
    assert diag.total_deviation_s == 2.0
    keys = {(p.temperature.receipt, p.return_rate.receipt)
            for p in diag.best.matching.pairs}
    assert keys == {("T10", "R11"), ("T12", "R13")}


def test_max_cardinality_beats_greedy_total_deviation(reference):
    gg = station_of(reference, "greedy_gap")
    assert gg["valid_pair_count"] == 2
    assert gg["total_deviation_s"] == pytest.approx(0.95)
    # A naive nearest-first pairing would have total deviation 0.15 s but
    # only one pair; cardinality is the leading objective.
    assert gg["legacy"]["pair_count"] == 2
    assert gg["legacy"]["duplicate_temperature_receipts"] == ["G-11"]


def test_pending_evidence_is_separated(reference):
    wo = station_of(reference, "window_only")
    assert wo["valid_pair_count"] == 0
    pending = {row["receipt"]: row for row in wo["pending_evidence"]}
    assert "W-NOTS" in pending
    assert pending["W-NOTS"]["measurement_time_s"] is None
    assert pending["W-NOTS"]["scrape_time_s"] == 300.0
    assert any("no measurement timestamp" in r for r in pending["W-NOTS"]["pending_reasons"])
    assert "W-NAN" in pending
    assert "never imputed from another station" in pending["W-NOTS"]["treatment"]


def test_cross_station_values_are_not_imported(reference):
    a = station_of(reference, "cross_station_a")
    b = station_of(reference, "cross_station_b")
    assert a["valid_pair_count"] == 0
    reasons = {row["receipt"]: row["reason"] for row in a["unpaired"]}
    assert "XA-NAN" in reasons
    assert reasons["XA-NAN"] == "no finite reading"
    assert b["valid_pair_count"] == 1
    assert b["genuine"]["detail"][0]["temperature_value"] == 23.0
    # Station A never acquires station B's 23.0 reading.
    assert all(p["temperature_value"] is None or not (p["temperature_value"] == 23.0)
               for p in a["genuine"]["detail"])


def test_legacy_reuse_and_distortion_locations(reference):
    ov = station_of(reference, "overlap_reuse")
    assert ov["legacy"]["duplicate_temperature_receipts"] == ["T-O10"]
    reasons = {row["reason"] for row in ov["legacy"]["distortion_locations"]}
    assert any("reused" in r for r in reasons)
    # Genuine pairing never reuses a temperature point.
    used = [p["temperature_receipt"] for p in ov["genuine"]["detail"]]
    assert len(used) == len(set(used))


def test_shuffled_physical_order_reproduces_digest(sealed, reference):
    shuffled = load_capture(sealed["shuffled"])
    replay = analyze_capture(shuffled, tolerance_s=1.0)
    assert report_digest(replay) == report_digest(reference)
    assert shuffled.sha256 != reference["capture"]["sha256"]
    for a, b in zip(replay["stations"], reference["stations"]):
        assert a["station"] == b["station"]
        assert a["valid_pair_count"] == b["valid_pair_count"]
        assert a["total_deviation_s"] == b["total_deviation_s"]
        assert [c["correlation"] for c in a["candidates"]] == \
               [c["correlation"] for c in b["candidates"]]
        assert [p["reason"] for p in a["unpaired"]] == \
               [p["reason"] for p in b["unpaired"]]


def test_seal_mismatch_is_rejected(sealed):
    with pytest.raises(CaptureError):
        load_capture(sealed["reference"], expected_sha256="0" * 64)


def test_history_reissue_reproduces_original_conclusions(sealed):
    with open(sealed["reference"], "rb"):
        pass
    historical = load_capture(sealed["history"])
    replay = analyze_capture(historical)
    assert historical.manifest["history"]["window_closed_utc"] == "2026-12-20T00:00:00Z"
    assert historical.manifest["history"]["origin_diagnostic_version"] == "v1"
    assert report_digest(replay) == sealed["digest"]


def test_value_text_is_the_raw_capture_token(sealed, reference):
    for station in reference["stations"]:
        for row in (station["legacy"]["input"]["temperature"]
                    + station["legacy"]["input"]["return_rate"]):
            if row["value"] is not None and not isinstance(row["value"], str) \
                    and row["value"] == row["value"] and abs(row["value"]) != float("inf"):
                assert row["value_text"] not in ("", None)
                assert float(row["value_text"]) == row["value"]
            elif row["value"] is None:
                assert row["value_text"] != "", "missing readings keep their raw token"



def test_enumerate_optimal_objectives():
    temps = [obs("temperature", "S", "a", 1.0, 10000),
             obs("temperature", "S", "b", 2.0, 11000)]
    rrs = [obs("return_rate", "S", "x", 10.0, 10900),
           obs("return_rate", "S", "y", 20.0, 11050)]
    matchings, meta = enumerate_optimal(temps, rrs, 1.0)
    assert meta["best_count"] == 2
    assert meta["best_cost_ms"] == 950
    chosen = matchings[0].sorted_pairs()
    keys = {(p.temperature.receipt, p.return_rate.receipt) for p in chosen}
    assert keys == {("a", "x"), ("b", "y")}


def test_one_observation_used_once():
    temps = [obs("temperature", "S", "a", 1.0, 10000),
             obs("temperature", "S", "b", 2.0, 10000)]
    rrs = [obs("return_rate", "S", "x", 10.0, 10000)]
    matchings, meta = enumerate_optimal(temps, rrs, 0.0)
    assert meta["best_count"] == 1
    for m in matchings:
        used = [p.temperature.receipt for p in m.pairs]
        assert len(used) == len(set(used))


def test_pearson_requires_real_values():
    assert pearson([1.0, 2.0, 3.0], [2.0, 4.0, 6.0]) == pytest.approx(1.0)
    assert pearson([1.0, float("nan")], [2.0, 3.0]) is None


def test_duplicate_sample_identity_is_surfaced():
    from scrape_pair_diag.report import duplicate_identities
    dup = obs("temperature", "S", "same", 1.0, 10000)
    other = obs("temperature", "S", "same", 2.0, 11000)
    found = duplicate_identities([dup, other])
    assert len(found) == 1
    assert found[0]["receipt"] == "same"
    assert len(found[0]["occurrences"]) == 2
    unique = duplicate_identities([dup, obs("temperature", "S", "x", 3.0, 10000)])
    assert unique == []


def test_fixture_archives_are_valid_tar(sealed):
    with tarfile.open(sealed["reference"]) as tf:
        names = tf.getnames()
    assert "manifest.json" in names
    assert "equivalence.prom" in names
