"""End-to-end acceptance for the daily report against the scripted sample.

The primary transport is the ``responses``-backed :class:`SampleTransport`,
which drives the *same* dispatcher as the real HTTP server through the real
python-gitlab client.  When loopback TCP binds are permitted, an additional
test runs the real threaded HTTP sample + python-gitlab over sockets.
"""

from __future__ import annotations

import csv
import json
import sqlite3
from pathlib import Path

import pytest

from daily_report.collector import Collector, SimulatedCrash
from daily_report.identity import BRANCH, TAG, RefKey
from daily_report.mock_transport import SampleTransport
from daily_report.report import build_report
from daily_report.sample_server import (
    BASE,
    NEW_HEAD,
    OLD_HEAD,
    SHARED,
    TAG_HEAD,
    SampleGitLabServer,
    can_bind_loopback,
)
from daily_report.store import ReportStore

PER_PAGE = 2
EXPECTED_SAGA_SHAS = {
    OLD_HEAD,
    "ab" * 20,  # OLD_MID
    SHARED,
    BASE,
    TAG_HEAD,
    "d1" * 20,  # TAG_MID
}


def _collect(
    transport: SampleTransport,
    db_path: Path,
    *,
    round_id: str | None = None,
    crash_after_page_save: int | None = None,
    max_attempts: int = 4,
) -> tuple[ReportStore, dict]:
    store = ReportStore(db_path)
    collector = Collector(
        transport.source(),
        store,
        per_page=PER_PAGE,
        max_attempts=max_attempts,
        retry_base_delay=0.0,
        crash_after_page_save=crash_after_page_save,
    )
    summary = collector.run(project_ref="42", round_id=round_id)
    return store, summary


def _ref_row(report: dict, kind: str, name: str) -> dict:
    matches = [
        r for r in report["ref_observations"]
        if r["ref_kind"] == kind and r["ref_name"] == name
    ]
    assert len(matches) == 1, f"expected exactly one {kind}:{name} row, got {len(matches)}"
    return matches[0]


# ---------------------------------------------------------------- saga A


def test_transient_force_push_recovery_order_and_shared_commit(tmp_path: Path) -> None:
    with SampleTransport(scenario="saga-transient", roster="release") as transport:
        db = tmp_path / "report.db"
        store, summary = _collect(transport, db, round_id="saga-a")
        try:
            report = build_report(store, "saga-a", source_url=transport.base_url)
        finally:
            store.close()

    assert summary["status"] == "completed"
    assert summary["scan_count"] == 2
    assert summary["commits_in_round"] == 6

    branch = _ref_row(report, BRANCH, "release")
    tag = _ref_row(report, TAG, "release")

    # Same-named branch and tag are separate rows with their own order.
    assert branch["observation_order"] == 1
    assert tag["observation_order"] == 2
    assert branch["ref_key"] != tag["ref_key"]

    # The branch pinned the OLD resolved head and completed the old chain.
    assert branch["status"] == "complete"
    assert branch["start_head"] == OLD_HEAD
    assert branch["end_head"] == OLD_HEAD
    assert branch["start_page"] == 1
    assert branch["last_success_page"] == 2
    assert branch["head_changed"] is False
    branch_types = [(o["type"], o["page"], o["outcome"]) for o in branch["observation_sequence"]]
    assert branch_types == [
        ("ref_resolve", None, "ok"),
        ("commits_page", 1, "ok"),
        ("commits_page", 2, "ok"),
    ]
    assert branch["sequence_seqs"] == sorted(branch["sequence_seqs"])

    # The same-named tag kept its original head and completed independently.
    assert tag["status"] == "complete"
    assert tag["start_head"] == TAG_HEAD
    assert tag["end_head"] == TAG_HEAD
    assert tag["last_success_page"] == 2
    tag_types = [(o["type"], o["page"]) for o in tag["observation_sequence"]]
    assert tag_types == [
        ("ref_resolve", None),
        ("commits_page", 1),
        ("commits_page", 2),
    ]

    # Global observation order is monotonic and the branch's first check
    # precedes its pages, which precede the tag's check.
    all_seqs = [o["seq"] for o in report["observations"]]
    assert all_seqs == sorted(all_seqs)
    assert branch["first_obs_seq"] < branch["sequence_seqs"][1] < branch["sequence_seqs"][2]
    assert branch["last_obs_seq"] < tag["first_obs_seq"]

    # Commit catalog: one row per project + full SHA, exactly the union.
    assert {c["sha"] for c in report["commits"]} == EXPECTED_SAGA_SHAS
    assert len({c["sha"] for c in report["commits"]}) == len(report["commits"])

    by_sha = {c["sha"]: c for c in report["commits"]}
    shared = by_sha[SHARED]
    base = by_sha[BASE]
    assert shared["ref_count"] == 2 and base["ref_count"] == 2
    assert {
        (s["ref_kind"], s["ref_name"], s["page"]) for s in shared["sources"]
    } == {(BRANCH, "release", 2), (TAG, "release", 2)}
    assert {
        (s["ref_kind"], s["ref_name"], s["page"]) for s in base["sources"]
    } == {(BRANCH, "release", 2), (TAG, "release", 2)}

    # The transient page-2 fault fired twice (503) then succeeded on attempt 3.
    assert transport.state.fault_attempts[f"{OLD_HEAD}|2"] == 3
    page2_statuses = [
        r["status"] for r in transport.requests()
        if r["path"] == "/projects/42/repository/commits"
        and r["query"].get("ref_name") == OLD_HEAD
        and str(r["query"].get("page")) == "2"
    ]
    assert page2_statuses == [503, 503, 200]
    # Force push happened only after old page 1 was delivered.
    assert transport.state.force_pushed is True
    assert transport.state.branch_heads["release"] == NEW_HEAD

    # Report artifacts were written and contain both identity rows.
    report_dir = Path(summary["output_dir"])
    assert (report_dir / "report.json").exists()
    assert (report_dir / "commits.csv").exists()
    assert (report_dir / "ref_observations.csv").exists()
    assert (report_dir / "daily_report.md").exists()
    with (report_dir / "ref_observations.csv").open(encoding="utf-8") as fh:
        csv_rows = list(csv.DictReader(fh))
    keys = {(r["ref_kind"], r["ref_name"]) for r in csv_rows}
    assert (BRANCH, "release") in keys and (TAG, "release") in keys
    md = (report_dir / "daily_report.md").read_text(encoding="utf-8")
    assert "各引用观察记录" in md and "branch" in md and "tag" in md


def test_redelivered_previous_page_adds_no_commit_or_attribution(
    tmp_path: Path,
) -> None:
    with SampleTransport(scenario="saga-transient", roster="release") as transport:
        db = tmp_path / "report.db"
        store, summary = _collect(transport, db, round_id="redeliver")
        rid = "redeliver"
        key = RefKey("42", BRANCH, "release")
        batch_key = ReportStore.batch_key_for(rid, key, OLD_HEAD, 1)
        payload = store.get_page_payload(batch_key)
        assert payload is not None and len(payload) == 2

        before_commits = store.count_commits("42")
        before_prov = store.conn.execute(
            "SELECT COUNT(*) FROM commit_provenance WHERE round_id=?", (rid,)
        ).fetchone()[0]
        before_obs = store.conn.execute(
            "SELECT COUNT(*) FROM observations WHERE round_id=?", (rid,)
        ).fetchone()[0]

        replay = store.save_page_batch(rid, key, OLD_HEAD, 1, payload)
        assert replay.duplicated is True

        assert store.count_commits("42") == before_commits == 6
        assert store.conn.execute(
            "SELECT COUNT(*) FROM commit_provenance WHERE round_id=?", (rid,)
        ).fetchone()[0] == before_prov == 8
        assert store.conn.execute(
            "SELECT COUNT(*) FROM observations WHERE round_id=?", (rid,)
        ).fetchone()[0] == before_obs
        store.close()


# ---------------------------------------------------------------- saga B


def test_persistent_continuation_loss_deletion_vs_unobserved(tmp_path: Path) -> None:
    with SampleTransport(scenario="baseline", roster="full") as transport:
        db = tmp_path / "report.db"
        store = ReportStore(db)

        baseline = Collector(
            transport.source(), store, per_page=PER_PAGE, max_attempts=3,
            retry_base_delay=0.0,
        ).run(project_ref="42", round_id="baseline", write_report=False)
        assert baseline["status"] == "completed"
        assert baseline["scan_count"] == 4

        # Arm the daily saga: old page 2 permanently broken, roster gap with
        # gone -> 404 and mystery -> 500.
        transport.control("arm", {"scenario": "saga-persistent"})
        transport.control("roster", {"roster": "gap"})

        daily = Collector(
            transport.source(), store, per_page=PER_PAGE, max_attempts=3,
            retry_base_delay=0.0,
        ).run(project_ref="42", round_id="daily", write_report=True,
              report_dir=tmp_path / "daily-report")
        report = build_report(store, "daily")
        store.close()

    assert daily["status"] == "partial"
    assert daily["partial"] == 1
    assert daily["deleted"] == 1
    assert daily["unobserved"] == 1
    assert daily["complete"] == 1

    branch = _ref_row(report, BRANCH, "release")
    tag = _ref_row(report, TAG, "release")
    gone = _ref_row(report, BRANCH, "gone")
    mystery = _ref_row(report, BRANCH, "mystery")

    # Branch reports the missing range and last successful page, and still
    # lists the new head discovered by the independent re-verification.
    assert branch["status"] == "partial"
    assert branch["start_head"] == OLD_HEAD
    assert branch["last_success_page"] == 1
    assert branch["missing_pages"] == [2]
    assert branch["missing_range"] and "2" in branch["missing_range"]
    assert "1" in branch["missing_range"]
    assert branch["end_head"] == NEW_HEAD
    assert branch["head_changed"] is True
    branch_seq = [(o["type"], o["page"], o["outcome"], o["http_status"], o["head_sha"])
                 for o in branch["observation_sequence"]]
    assert branch_seq[0] == ("ref_resolve", None, "ok", 200, OLD_HEAD)
    assert branch_seq[1] == ("commits_page", 1, "ok", 200, OLD_HEAD)
    assert ("head_recheck", None, "ok", 200, NEW_HEAD) in branch_seq
    # The failed continuation page must not be recorded as a page observation.
    assert all(not (o["type"] == "commits_page" and o["page"] == 2)
               for o in branch["observation_sequence"])

    # The adjacent same-named tag finishes the round normally, unchanged.
    assert tag["status"] == "complete"
    assert tag["end_head"] == TAG_HEAD
    assert tag["last_success_page"] == 2
    assert [o["page"] for o in tag["observation_sequence"]
            if o["type"] == "commits_page"] == [1, 2]

    # Confirmed deletion ONLY from an actual 404 verification request.
    assert gone["status"] == "deleted_confirmed"
    assert len(gone["observation_sequence"]) == 1
    del_obs = gone["observation_sequence"][0]
    assert del_obs["type"] == "deletion_check"
    assert del_obs["outcome"] == "not_found"
    assert del_obs["http_status"] == 404

    # A failing verification is "still unobserved", never a deletion.
    assert mystery["status"] == "unobserved"
    mystery_obs = mystery["observation_sequence"][0]
    assert mystery_obs["type"] == "deletion_check"
    assert mystery_obs["outcome"] == "error"
    assert mystery_obs["http_status"] == 500

    # Registry persistence keeps the two categories separate.
    conn = sqlite3.connect(db)
    try:
        gone_reg = conn.execute(
            "SELECT registry_status, deleted_round, last_known_head FROM refs "
            "WHERE project_key='42' AND kind='branch' AND name='gone'"
        ).fetchone()
        mystery_reg = conn.execute(
            "SELECT registry_status, deleted_round, last_known_head FROM refs "
            "WHERE project_key='42' AND kind='branch' AND name='mystery'"
        ).fetchone()
        release_reg = conn.execute(
            "SELECT registry_status, last_known_head FROM refs "
            "WHERE project_key='42' AND kind='branch' AND name='release'"
        ).fetchone()
        gone_attempts = conn.execute(
            "SELECT COUNT(*) FROM http_attempts WHERE round_id='daily' "
            "AND ref_name='gone'"
        ).fetchone()[0]
        mystery_attempts = conn.execute(
            "SELECT COUNT(*) FROM http_attempts WHERE round_id='daily' "
            "AND ref_name='mystery'"
        ).fetchone()[0]
        page2_attempts = conn.execute(
            "SELECT COUNT(*) FROM http_attempts WHERE round_id='daily' "
            "AND obs_type='commits_page' AND page=2"
        ).fetchone()[0]
    finally:
        conn.close()
    assert gone_reg[0] == "deleted_confirmed" and gone_reg[1] == "daily"
    assert gone_reg[2] == "f0" * 20  # last known head from the baseline round
    assert mystery_reg[0] == "active"
    assert mystery_reg[1] is None  # never confirmed deleted
    assert mystery_reg[2] == "f1" * 20  # last known head retained
    assert release_reg == ("active", NEW_HEAD)
    assert gone_attempts == 0          # 404 is terminal, no retry noise
    assert mystery_attempts == 3       # bounded retries on 500
    assert page2_attempts == 3         # persistent page failure retried

    # In the daily round the branch only contributed page-1 commits; the
    # shared commit came from the tag (branch page 2 was never delivered).
    daily_shas = {c["sha"]: c for c in report["commits"]}
    assert OLD_HEAD in daily_shas and "ab" * 20 in daily_shas
    assert SHARED in daily_shas
    shared_sources = {
        (s["ref_kind"], s["ref_name"]) for s in daily_shas[SHARED]["sources"]
    }
    assert shared_sources == {(TAG, "release")}

    md = (tmp_path / "daily-report" / "daily_report.md").read_text(encoding="utf-8")
    assert "确认删除" in md and "未观测" in md
    assert "branch:gone" in md and "branch:mystery" in md


# ---------------------------------------------------------------- saga C


def test_crash_after_page_save_restart_yields_same_facts(tmp_path: Path) -> None:
    db_crash = tmp_path / "crash.db"
    db_clean = tmp_path / "clean.db"

    with SampleTransport(scenario="saga-crash", roster="release") as transport:
        store = ReportStore(db_crash)
        collector = Collector(
            transport.source(), store, per_page=PER_PAGE, max_attempts=4,
            retry_base_delay=0.0, crash_after_page_save=1,
        )
        with pytest.raises(SimulatedCrash):
            collector.run(project_ref="42", round_id="crash-round", write_report=False)

        # The page batch is durable while the progress cursor is still at 0.
        scan = store.get_scan(
            "crash-round", RefKey("42", BRANCH, "release")
        )
        assert scan is not None and scan["last_success_page"] == 0
        assert scan["start_head"] == OLD_HEAD
        assert store.conn.execute(
            "SELECT COUNT(*) FROM page_batches WHERE round_id='crash-round'"
        ).fetchone()[0] == 1
        assert store.count_commits("42") == 2
        assert store.conn.execute(
            "SELECT COUNT(*) FROM commit_provenance WHERE round_id='crash-round'"
        ).fetchone()[0] == 2
        store.close()

        # Restart as a brand-new process would: reopen the same database and
        # resume the same round without the crash hook.
        resumed = ReportStore(db_crash)
        try:
            second = Collector(
                transport.source(), resumed, per_page=PER_PAGE, max_attempts=4,
                retry_base_delay=0.0,
            )
            result = second.run(
                project_ref="42", round_id="crash-round", write_report=False
            )
            assert result["status"] == "completed"
            crash_shas = resumed.all_commit_shas("42")
            crash_attr = resumed.attribution_tuples("crash-round")
            crash_scans = {
                (r["kind"], r["name"]): (
                    r["status"], r["start_head"], r["end_head"], r["last_success_page"]
                )
                for r in resumed.list_scans("crash-round")
            }
            prov_rows = resumed.conn.execute(
                "SELECT COUNT(*) FROM commit_provenance"
            ).fetchone()[0]
            prov_distinct = resumed.conn.execute(
                "SELECT COUNT(*) FROM (SELECT DISTINCT project_key, sha, obs_id "
                "FROM commit_provenance)"
            ).fetchone()[0]
        finally:
            resumed.close()

        # The redelivered old page 1 was requested again after restart.
        old_page1_requests = [
            r for r in transport.requests()
            if r["path"] == "/projects/42/repository/commits"
            and r["query"].get("ref_name") == OLD_HEAD
            and str(r["query"].get("page")) == "1"
        ]
        assert len(old_page1_requests) >= 2
        assert all(r["status"] == 200 for r in old_page1_requests)

    # Clean reference run against a fresh script state.
    with SampleTransport(scenario="saga-crash", roster="release") as clean_transport:
        clean_store = ReportStore(db_clean)
        try:
            clean = Collector(
                clean_transport.source(), clean_store, per_page=PER_PAGE,
                max_attempts=4, retry_base_delay=0.0,
            )
            clean.run(project_ref="42", round_id="clean-round", write_report=False)
            clean_shas = clean_store.all_commit_shas("42")
            clean_attr = clean_store.attribution_tuples("clean-round")
            clean_scans = {
                (r["kind"], r["name"]): (
                    r["status"], r["start_head"], r["end_head"], r["last_success_page"]
                )
                for r in clean_store.list_scans("clean-round")
            }
        finally:
            clean_store.close()

    assert crash_shas == clean_shas == EXPECTED_SAGA_SHAS
    assert crash_attr == clean_attr
    assert crash_scans == clean_scans
    assert prov_rows == prov_distinct == 8  # no duplicated attribution


# ---------------------------------------------------------------- real TCP


@pytest.mark.skipif(
    not can_bind_loopback(),
    reason="environment forbids loopback TCP bind; SampleTransport covers the same dispatcher",
)
def test_real_tcp_sample_server_over_python_gitlab(tmp_path: Path) -> None:
    with SampleGitLabServer(
        scenario="saga-transient", roster="release", port=0
    ) as server:
        db = tmp_path / "tcp.db"
        store = ReportStore(db)
        from daily_report.gitlab_source import GitLabSource

        source = GitLabSource(server.base_url, token="sample", timeout=10)
        collector = Collector(
            source, store, per_page=PER_PAGE, max_attempts=4, retry_base_delay=0.0
        )
        summary = collector.run(project_ref="42", round_id="tcp-round")
        report = build_report(store, "tcp-round")
        store.close()

    assert summary["status"] == "completed"
    branch = _ref_row(report, BRANCH, "release")
    tag = _ref_row(report, TAG, "release")
    assert branch["status"] == "complete" and tag["status"] == "complete"
    assert {c["sha"] for c in report["commits"]} == EXPECTED_SAGA_SHAS
    assert server.state.fault_attempts[f"{OLD_HEAD}|2"] == 3


def test_cli_report_rebuild_from_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from daily_report.cli import main as cli_main

    db = tmp_path / "state" / "report.db"
    store = ReportStore(db)
    store.create_round("cli-round")
    key = RefKey("42", BRANCH, "release")
    store.ensure_scan("cli-round", key, 1)
    store.set_scan_start("cli-round", key, start_head=OLD_HEAD, obs_seq=1)
    store.save_page_batch(
        "cli-round", key, OLD_HEAD, 1,
        [{"sha": OLD_HEAD, "short_id": OLD_HEAD[:8], "title": "x",
          "author_name": "a", "parent_ids": []}],
    )
    store.update_scan("cli-round", key, status="complete", end_head=OLD_HEAD,
                      last_success_page=1)
    store.finish_round("cli-round", "completed")
    store.close()

    out = tmp_path / "cli-report"
    rc = cli_main([
        "report", "--workdir", str(tmp_path / "state"),
        "--round-id", "cli-round", "--output", str(out),
    ])
    assert rc == 0
    assert (out / "report.json").exists()
    data = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert data["summary"]["commit_count"] == 1
