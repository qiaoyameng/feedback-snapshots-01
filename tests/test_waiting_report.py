"""Executable specification for the two-factory waiting-time compliance report.

These tests exercise the whole evidence chain the task asks for:

* offline scrape bodies are real ``prometheus_client`` exposition text and are
  re-parsed by the library parser;
* W1 threshold 0.25 s yields only the provable joint interval [9, 13] with the
  old station / 200 ms / 300 ms buckets named as the constraint;
* the late certified 250 ms tier promotes W1 to the exact joint count 11 while
  the earlier interval edition stays reopenable;
* the W2 identity break + missing scrape is rejected across the breakpoint and
  the certified shared segments are still aggregated; single-station chains and
  raw scrapes remain queryable;
* adding the single-station W3 window leaves W1/W2 cells untouched;
* regenerating archives from the generator and re-reading them in a temp
  workspace reproduces the same numbers, and replaying an archived edition
  twice gives identical denominators.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from prometheus_client.parser import text_string_to_metric_families

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from waiting_report.analyze import build_issue, denominator_signature  # noqa: E402
from waiting_report.checks import load_spec, run_headline_checks  # noqa: E402
from waiting_report.cli import replay_issue  # noqa: E402
from waiting_report.fixtures import generate_all  # noqa: E402
from waiting_report.render import write_issue_report  # noqa: E402
from waiting_report.analyze import evaluate_threshold  # noqa: E402
from waiting_report.scrapeio import BucketPoint  # noqa: E402

SPEC = load_spec(ROOT)
ISSUES = {issue["id"]: issue for issue in SPEC["issues"]}
BUNDLES_ROOT = ROOT / "offline_scrapes" / "bundles"


def build(issue_id: str, root: Path = ROOT) -> dict:
    return build_issue(root, SPEC, ISSUES[issue_id])


def period(report: dict, period_id: str) -> dict:
    return next(item for item in report["periods"] if item["period_id"] == period_id)


# ---------------------------------------------------------------------------
# Real offline text evidence
# ---------------------------------------------------------------------------


def test_committed_archives_are_real_prometheus_text_roundtrip():
    txt_files = sorted(BUNDLES_ROOT.rglob("*.txt"))
    assert len(txt_files) >= 20
    for txt_path in txt_files:
        text = txt_path.read_text(encoding="utf-8")
        assert text.startswith("# HELP ")
        assert "# TYPE " in text
        families = list(text_string_to_metric_families(text))
        assert any(family.type == "histogram" for family in families)
        histogram = next(family for family in families if family.type == "histogram")
        bucket_samples = [s for s in histogram.samples if s.name.endswith("_bucket")]
        assert any(s.labels.get("le") == "+Inf" for s in bucket_samples)


def test_w1_endpoint_text_carries_the_exact_scenario_counts():
    old_final = (
        BUNDLES_ROOT
        / "b01-w1-interval/old-mill/2026-12-01/w1/20261201T010000Z.txt"
    )
    families = list(text_string_to_metric_families(old_final.read_text(encoding="utf-8")))
    histogram = next(f for f in families if f.name == "factory_wait_duration_ms")
    buckets = {s.labels["le"]: s.value for s in histogram.samples if s.name.endswith("_bucket")}
    count = next(s.value for s in histogram.samples if s.name == "factory_wait_duration_ms_count")
    assert count == 10
    assert buckets["200.0"] == 4
    assert buckets["300.0"] == 8
    assert "250.0" not in buckets

    cert = (
        BUNDLES_ROOT
        / "b02-w1-cert250/old-mill/2026-12-01/w1/certified-250ms-20261201T020000Z.txt"
    )
    cert_families = list(text_string_to_metric_families(cert.read_text(encoding="utf-8")))
    cert_hist = next(f for f in cert_families if f.name == "factory_wait_duration_ms")
    cert_buckets = {
        s.labels["le"]: s.value for s in cert_hist.samples if s.name.endswith("_bucket")
    }
    assert cert_buckets["250.0"] == 6
    assert cert_buckets["200.0"] == 4
    assert cert_buckets["300.0"] == 8

    new_final = (
        BUNDLES_ROOT
        / "b01-w1-interval/new-line/2026-12-01/w1/20261201T010000Z.txt"
    )
    new_families = list(text_string_to_metric_families(new_final.read_text(encoding="utf-8")))
    new_hist = next(f for f in new_families if f.name == "factory_wait_duration_seconds")
    new_buckets = {
        s.labels["le"]: s.value for s in new_hist.samples if s.name.endswith("_bucket")
    }
    new_count = next(
        s.value for s in new_hist.samples
        if s.name == "factory_wait_duration_seconds_count"
    )
    assert new_count == 8
    assert new_buckets["0.25"] == 5


# ---------------------------------------------------------------------------
# W1 threshold 0.25 s: interval edition and corrected exact edition
# ---------------------------------------------------------------------------


def test_w1_v1_publishes_only_interval_9_to_13():
    report = build("WRR-20261201-W1-V1")
    w1 = period(report, "w1-20261201")
    old = w1["stations"]["old-mill"]
    new = w1["stations"]["new-line"]
    joint = w1["joint"]

    assert old["denominator_certified"] == 10
    assert old["primary_verdict"]["status"] == "interval"
    assert (old["primary_verdict"]["lower"], old["primary_verdict"]["upper"]) == (4, 8)
    assert old["primary_verdict"]["lower_bucket"]["display"] == "200 ms"
    assert old["primary_verdict"]["upper_bucket"]["display"] == "300 ms"

    assert new["denominator_certified"] == 8
    assert new["primary_verdict"]["status"] == "exact"
    assert new["primary_verdict"]["exact"] == 5
    assert new["primary_verdict"]["exact_boundary"]["display"] == "0.25 s"

    assert joint["status"] == "interval"
    assert joint["bounds"] == {"lower": 9, "upper": 13}
    assert joint["compliant_exact"] is None
    assert "9–13" in joint["display"]

    assert len(joint["constraints"]) == 1
    constraint = joint["constraints"][0]
    assert constraint["station_id"] == "old-mill"
    assert constraint["lower_bucket"]["cumulative"] == 4
    assert constraint["upper_bucket"]["cumulative"] == 8
    assert constraint["missing_aligned_boundary"]["display"] == "250 ms"
    assert joint["denominators_by_station"] == {"old-mill": 10, "new-line": 8}


def test_w1_v2_certified_250_bucket_gives_exact_11():
    report = build("WRR-20261201-W1-V2")
    w1 = period(report, "w1-20261201")
    old = w1["stations"]["old-mill"]
    joint = w1["joint"]

    profile = old["certified_profile"]
    assert profile["consistent"] is True
    assert profile["verdict"]["status"] == "exact"
    assert profile["verdict"]["exact"] == 6
    assert "certified-250ms" in profile["source_ref"]
    assert old["primary_evidence"] == "certified_profile"
    assert old["certified_exact_compliant"] == 6
    assert old["bucket_tier_verdict"]["status"] == "interval"
    assert (old["bucket_tier_verdict"]["lower"],
            old["bucket_tier_verdict"]["upper"]) == (4, 8)

    assert joint["status"] == "exact"
    assert joint["compliant_exact"] == 11
    assert joint["bounds"] == {"lower": 11, "upper": 11}


def test_v1_edition_remains_interval_after_later_bundles_exist():
    v1 = build("WRR-20261201-W1-V1")
    assert period(v1, "w1-20261201")["joint"]["bounds"] == {"lower": 9, "upper": 13}


# ---------------------------------------------------------------------------
# W2 identity break + missing scrape
# ---------------------------------------------------------------------------


def test_w2_break_crossing_growth_is_rejected_but_shared_segments_count():
    report = build("WRR-20261202-W2")
    w2 = period(report, "w2-20261202")
    old = w2["stations"]["old-mill"]
    new = w2["stations"]["new-line"]
    joint = w2["joint"]

    assert len(new["breaks"]) == 1
    break_event = new["breaks"][0]
    assert break_event["interval"] == ["2026-12-02T09:20:00Z", "2026-12-02T09:40:00Z"]
    assert break_event["identity_from"] == "2026-12-02T09:00:00Z"
    assert break_event["identity_to"] == "2026-12-02T09:25:00Z"
    assert break_event["identity_changed"] is True
    assert "IDENTITY_CHANGED" in break_event["reasons"]
    assert "MISSING_SCRAPE" in break_event["reasons"]
    assert break_event["missing_slots"] == 1
    assert new["missing_slots"][0]["estimated_slot"] == "2026-12-02T09:30:00Z"

    naive = new["naive_head_tail"]
    assert naive["certified"] is False
    assert naive["buckets_monotonic_across_endpoints"] is True
    assert naive["head_count"] == 0
    assert naive["tail_count"] == 9
    assert naive["head_tail_count_growth"] == 9
    assert naive["naive_verdict"]["exact"] == 5

    certified_intervals = [
        [pair["start"], pair["end"]] for pair in new["pairs"] if pair["certified"]
    ]
    assert ["2026-12-02T09:20:00Z", "2026-12-02T09:40:00Z"] not in certified_intervals
    assert len(certified_intervals) == 4

    assert [chain["denominator"] for chain in new["chains"]] == [7, 5]
    assert len(new["scrapes"]) == 6
    assert old["denominator_certified"] == 13
    assert (old["primary_verdict"]["lower"], old["primary_verdict"]["upper"]) == (5, 11)
    assert len(old["scrapes"]) == 7

    assert joint["status"] == "interval"
    assert joint["bounds"] == {"lower": 10, "upper": 14}
    assert joint["denominators_by_station"] == {"old-mill": 7, "new-line": 12}
    assert len(joint["shared_window"]["intervals"]) == 4
    constraint = joint["constraints"][0]
    assert constraint["station_id"] == "old-mill"
    assert (constraint["lower_bucket"]["cumulative"],
            constraint["upper_bucket"]["cumulative"]) == (2, 6)

    excluded_break = [item for item in joint["excluded_intervals"] if item["count_delta"] is None]
    assert len(excluded_break) == 1
    assert "IDENTITY_CHANGED" in excluded_break[0]["reasons"]


# ---------------------------------------------------------------------------
# W3 additive single-station window and edition isolation
# ---------------------------------------------------------------------------


def test_w3_is_single_station_and_does_not_change_prior_periods():
    w2_issue = build("WRR-20261202-W2")
    all_issue = build("WRR-20261203-ALL")

    w3 = period(all_issue, "w3-20261203")
    assert w3["joint"]["status"] == "single_station_window"
    assert list(w3["stations"].keys()) == ["old-mill"]
    old_w3 = w3["stations"]["old-mill"]
    assert old_w3["denominator_certified"] == 6
    assert (old_w3["primary_verdict"]["lower"],
            old_w3["primary_verdict"]["upper"]) == (2, 4)

    assert period(all_issue, "w1-20261201") == period(w2_issue, "w1-20261201")
    assert period(all_issue, "w2-20261202") == period(w2_issue, "w2-20261202")


# ---------------------------------------------------------------------------
# Determinism, replay and committed artifacts
# ---------------------------------------------------------------------------


def test_rebuild_is_canonically_deterministic():
    first = build("WRR-20261201-W1-V1")
    second = build("WRR-20261201-W1-V1")
    assert denominator_signature(first) == denominator_signature(second)
    assert json.dumps(first, sort_keys=True, ensure_ascii=False) == json.dumps(
        second, sort_keys=True, ensure_ascii=False
    )


def test_committed_issue_reports_match_engine_rebuild():
    for issue_id in ISSUES:
        stored_path = ROOT / "reports" / "issues" / issue_id / "report.json"
        assert stored_path.is_file(), f"缺少已签发报告 {stored_path}"
        stored = json.loads(stored_path.read_text(encoding="utf-8"))
        fresh = build(issue_id)
        assert stored == fresh, f"{issue_id} 的签发 JSON 与档案重算结果不一致，请重跑 issue-all"
        assert (ROOT / "reports" / "issues" / issue_id / "report.md").is_file()


def test_replay_older_archive_twice_has_identical_denominators():
    evidence = replay_issue(ROOT, SPEC, "WRR-20261201-W1-V1", times=2)
    assert evidence["times"] == 2
    assert evidence["denominators_identical_across_runs"] is True
    assert evidence["canonical_reports_identical_across_runs"] is True
    assert evidence["stored_issue_matches_replay"] is True
    assert evidence["replay_ok"] is True
    evidence_path = ROOT / "reports" / "replay" / "WRR-20261201-W1-V1.json"
    assert evidence_path.is_file()


def test_generate_then_reread_in_temp_workspace_reproduces_numbers(tmp_path):
    generated = generate_all(tmp_path)
    assert any(path.name == "bundle.json" for path in generated)
    assert (tmp_path / "offline_scrapes" / "bundles" / "b01-w1-interval" / "bundle.json").is_file()

    v1 = build_issue(tmp_path, SPEC, ISSUES["WRR-20261201-W1-V1"])
    joint_v1 = period(v1, "w1-20261201")["joint"]
    assert joint_v1["bounds"] == {"lower": 9, "upper": 13}

    v2 = build_issue(tmp_path, SPEC, ISSUES["WRR-20261201-W1-V2"])
    joint_v2 = period(v2, "w1-20261201")["joint"]
    assert joint_v2["status"] == "exact"
    assert joint_v2["compliant_exact"] == 11

    report = build_issue(tmp_path, SPEC, ISSUES["WRR-20261201-W1-V1"])
    write_issue_report(tmp_path, report)
    evidence = replay_issue(tmp_path, SPEC, "WRR-20261201-W1-V1", times=2)
    assert evidence["replay_ok"] is True


def test_headline_checklist_passes():
    failures = [check for check in run_headline_checks(ROOT) if not check["ok"]]
    assert failures == [], [f"{c['name']}: {c['detail']}" for c in failures]


# ---------------------------------------------------------------------------
# Unit semantics for threshold evaluation across units
# ---------------------------------------------------------------------------


def test_threshold_evaluation_normalizes_ms_and_s():
    old_buckets = [
        BucketPoint("100.0", 100.0, 1),
        BucketPoint("200.0", 200.0, 4),
        BucketPoint("300.0", 300.0, 8),
        BucketPoint("500.0", 500.0, 9),
    ]
    old_cfg = {"bucket_unit": "ms", "bucket_unit_display": "ms", "to_seconds": 0.001}
    verdict = evaluate_threshold(old_buckets, 10, 0.25, old_cfg)
    assert verdict["status"] == "interval"
    assert (verdict["lower"], verdict["upper"]) == (4, 8)

    certified = old_buckets + [BucketPoint("250.0", 250.0, 6)]
    certified.sort(key=lambda point: point.le_value)
    corrected = evaluate_threshold(certified, 10, 0.25, old_cfg)
    assert corrected["status"] == "exact"
    assert corrected["exact"] == 6

    new_buckets = [
        BucketPoint("0.1", 0.1, 2),
        BucketPoint("0.25", 0.25, 5),
        BucketPoint("0.5", 0.5, 6),
    ]
    new_cfg = {"bucket_unit": "s", "bucket_unit_display": "s", "to_seconds": 1.0}
    new_verdict = evaluate_threshold(new_buckets, 8, 0.25, new_cfg)
    assert new_verdict["status"] == "exact"
    assert new_verdict["exact"] == 5


# ---------------------------------------------------------------------------
# CLI smoke tests against the committed workspace
# ---------------------------------------------------------------------------


def test_cli_check_command_exits_zero():
    result = subprocess.run(
        [sys.executable, "-m", "waiting_report.cli", "check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "FAIL" not in result.stdout
    assert "15/15" in result.stdout


def test_cli_reopen_v1_prints_interval_report():
    result = subprocess.run(
        [sys.executable, "-m", "waiting_report.cli", "reopen", "WRR-20261201-W1-V1"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert "WRR-20261201-W1-V1" in result.stdout
    assert "9–13" in result.stdout
    assert "旧站" in result.stdout
