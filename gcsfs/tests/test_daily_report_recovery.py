"""Tests for the resumable, auditable regional daily-report recovery tool.

These tests encode the E/P/R scenario from the task statement:

* ``E`` is a real zero-byte object and must be confirmed as a zero-row
  delivery (not a missing object, not a directory marker).
* The first paginated page carries the prefix ``P``; a later page carries the
  report ``R`` under ``P``. ``P`` explains the discovery path to ``R``.
* A flat rescan returns a zero-byte directory marker with the same name
  ``P``; it is never opened as a report and never counts as child coverage.
* The first run disconnects after page one; the persisted page credential is
  still replayable after the scope changes to flat. Only real object
  coverage advances recovery; retries fetch only unconfirmed ranges.
* The final report audits the objects actually opened, their generations and
  every valid coverage, and never infers that one marker means all children
  are complete.
"""

import json

from gcsfs.daily_report_recovery import (
    STATUS_COMPLETE,
    STATUS_INTERRUPTED,
    Checkpoint,
    InMemoryReportStore,
    QueryScope,
    ReportObject,
    ScopeMode,
    StoredVersion,
    build_canonical_scenario,
    is_directory_marker,
    run_recovery,
)

ROOT = "region-daily/"
E_KEY = ROOT + "E.csv"
P_PREFIX = ROOT + "P/"
P_MARKER_KEY = P_PREFIX
R_KEY = P_PREFIX + "R-2026-12-11.csv"
E_GEN = 1001
P_MARKER_GEN = 2001
R_GEN = 2002
R_BYTES = (
    b"date,region,report,rows\n2026-12-11,P-east,daily,42\n2026-12-11,P-west,daily,17\n"
)


def test_canonical_scenario_first_run_interrupts_after_first_page(tmp_path):
    scenario = build_canonical_scenario()
    checkpoint_path = tmp_path / "checkpoint.json"

    first = run_recovery(
        scenario.store,
        scenario.root_prefix,
        mode=ScopeMode.HIERARCHICAL,
        page_size=2,
        checkpoint_path=checkpoint_path,
        run_id="epr-run",
    )

    assert first.status == STATUS_INTERRUPTED
    assert first.interrupt_error is not None
    assert "ConnectionError" in first.interrupt_error

    # Exactly two listing calls were attempted: page one and the failed page two.
    assert scenario.store.list_call_count == 2
    first_call, second_call = scenario.store.list_calls
    assert first_call["credential"] is None
    assert second_call["credential"] == first.coverages[0].next_credential

    # Page one covered E (real zero-byte report) and the prefix P.
    page_one = first.coverages[0]
    assert page_one.coverage_id == "C001"
    assert [o["name"] for o in page_one.real_objects] == [E_KEY]
    assert page_one.prefixes == [P_PREFIX]
    assert page_one.next_credential is not None
    assert page_one.advances_recovery is True

    # E was actually opened once and confirmed as a zero-row delivery.
    assert scenario.store.open_log == [{"name": E_KEY, "generation": E_GEN, "bytes": 0}]
    assert len(first.opened_objects) == 1
    opened_e = first.opened_objects[0]
    assert opened_e.name == E_KEY
    assert opened_e.generation == E_GEN
    assert opened_e.size == 0
    assert opened_e.bytes_read == 0
    assert opened_e.row_count == 0
    assert opened_e.zero_row is True
    assert opened_e.outcome == "zero_row_delivery"

    # R has not been observed yet.
    assert all(release.name != R_KEY for release in first.deliveries)

    # The checkpoint on disk carries the replayable page credential.
    on_disk = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    assert on_disk["status"] == STATUS_INTERRUPTED
    assert len(on_disk["pending"]) == 1
    pending = on_disk["pending"][0]
    assert pending["credential"] == page_one.next_credential
    assert pending["scope"]["delimiter"] == "/"
    reloaded = Checkpoint.load(checkpoint_path)
    assert reloaded.pending[0].credential == page_one.next_credential


def test_canonical_resume_with_flat_scope_replays_old_credential(tmp_path):
    scenario = build_canonical_scenario()
    checkpoint_path = tmp_path / "checkpoint.json"

    first = run_recovery(
        scenario.store,
        scenario.root_prefix,
        mode=ScopeMode.HIERARCHICAL,
        page_size=2,
        checkpoint_path=checkpoint_path,
    )
    old_token = first.coverages[0].next_credential
    assert first.status == STATUS_INTERRUPTED

    final = run_recovery(
        scenario.store,
        checkpoint_path=checkpoint_path,
        new_scope=QueryScope(prefix=scenario.root_prefix, delimiter=None, page_size=1),
    )

    assert final.status == STATUS_COMPLETE
    assert final.interrupt_error is None

    # The resume's first listing call replays the OLD page credential; page one
    # of the original hierarchical chain is never fetched again.
    resume_calls = scenario.store.list_calls[2:]
    assert resume_calls[0]["credential"] == old_token
    assert resume_calls[0]["scope"]["delimiter"] == "/"
    flat_calls = resume_calls[1:]
    assert all(call["scope"]["delimiter"] is None for call in flat_calls)
    assert flat_calls[0]["credential"] is None

    # The old credential is self-contained: it resolves the original query even
    # when handed to the store together with a different (flat) scope.
    replay_page = scenario.store.list_page(
        QueryScope(prefix=ROOT, delimiter=None, page_size=1), old_token
    )
    assert [obj.name for obj in replay_page.objects] == [R_KEY]


def test_canonical_final_report_confirms_e_and_publishes_r_once(tmp_path):
    scenario = build_canonical_scenario()
    checkpoint_path = tmp_path / "checkpoint.json"

    run_recovery(
        scenario.store,
        scenario.root_prefix,
        mode=ScopeMode.HIERARCHICAL,
        page_size=2,
        checkpoint_path=checkpoint_path,
    )
    report = run_recovery(
        scenario.store,
        checkpoint_path=checkpoint_path,
        new_scope=QueryScope(prefix=scenario.root_prefix, delimiter=None, page_size=1),
    )

    assert report.status == STATUS_COMPLETE

    # Exactly two objects were actually opened: E (zero bytes) and R (content).
    assert scenario.store.open_log == [
        {"name": E_KEY, "generation": E_GEN, "bytes": 0},
        {"name": R_KEY, "generation": R_GEN, "bytes": len(R_BYTES)},
    ]
    assert {f"{o.name}#{o.generation}" for o in report.opened_objects} == {
        f"{E_KEY}#{E_GEN}",
        f"{R_KEY}#{R_GEN}",
    }

    # E is a zero-row delivery; R has two rows and is released exactly once.
    deliveries = {release.name: release for release in report.deliveries}
    assert set(deliveries) == {E_KEY, R_KEY}
    assert deliveries[E_KEY].zero_row is True
    assert deliveries[E_KEY].row_count == 0
    assert deliveries[E_KEY].outcome == "zero_row_delivery"
    assert deliveries[R_KEY].zero_row is False
    assert deliveries[R_KEY].row_count == 2
    assert deliveries[R_KEY].generation == R_GEN
    assert len(report.deliveries) == 2

    # Versions observed per object (the marker generation is tracked separately).
    assert report.versions[E_KEY] == [E_GEN]
    assert report.versions[R_KEY] == [R_GEN]
    assert report.versions[P_MARKER_KEY] == [P_MARKER_GEN]

    # R's discovery path is explained by prefix P seen on page one.
    r_path = deliveries[R_KEY].discovery_path
    assert any(part == f"prefix:{P_PREFIX}" for part in r_path)
    assert any(f"object:{R_KEY}#{R_GEN}" in part for part in r_path)
    r_discovery = next(item for item in report.discovery_paths if item["name"] == R_KEY)
    assert r_discovery["coverage_id"] == deliveries[R_KEY].coverage_id
    assert r_discovery["path"][0] == f"prefix:{P_PREFIX}"

    # The P marker from the flat scan is recorded as a marker, never opened.
    assert len(report.directory_markers) == 1
    marker = report.directory_markers[0]
    assert marker.name == P_MARKER_KEY
    assert marker.generation == P_MARKER_GEN
    assert marker.size == 0
    assert marker.reason
    assert not any(opened.name == P_MARKER_KEY for opened in report.opened_objects)

    # Five coverages: hierarchical page1 (E+P), hierarchical page2 (R),
    # flat pages E / P-marker-only / R.
    assert [coverage.coverage_id for coverage in report.coverages] == [
        "C001",
        "C002",
        "C003",
        "C004",
        "C005",
    ]
    marker_coverage = report.coverages[3]
    assert marker_coverage.kind == "directory_marker"
    assert marker_coverage.real_objects == []
    assert marker_coverage.markers[0]["name"] == P_MARKER_KEY
    assert marker_coverage.advances_recovery is False
    assert "not a daily report" in marker_coverage.note

    r_coverage = report.coverages[1]
    assert [o["name"] for o in r_coverage.real_objects] == [R_KEY]
    assert r_coverage.newly_verified == [f"{R_KEY}#{R_GEN}"]

    # The repeated sightings of E and R in the flat scope do not re-open or
    # re-release them (same queried generations).
    flat_e_coverage = report.coverages[2]
    flat_r_coverage = report.coverages[4]
    assert flat_e_coverage.newly_verified == []
    assert flat_r_coverage.newly_verified == []

    # Audit JSON is complete and serializable.
    payload = json.loads(report.to_json())
    assert payload["status"] == "complete"
    assert len(payload["opened_objects"]) == 2
    assert len(payload["coverages"]) == 5
    assert any("Directory marker" in warning for warning in payload["warnings"])

    # Completeness for P is backed by real R coverage, not by the marker.
    p_completeness = report.completeness[P_PREFIX]
    assert p_completeness["state"] == "confirmed_by_real_coverage"
    assert f"{R_KEY}#{R_GEN}" in p_completeness["reports"]
    assert P_MARKER_KEY in p_completeness["directory_markers"]


def test_flat_marker_only_page_does_not_imply_children_complete(tmp_path):
    store = InMemoryReportStore({P_MARKER_KEY: [StoredVersion(P_MARKER_GEN, b"")]})
    report = run_recovery(
        store,
        ROOT,
        mode=ScopeMode.FLAT,
        page_size=1,
        checkpoint_path=tmp_path / "flat-cp.json",
    )

    assert report.status == STATUS_COMPLETE
    assert report.opened_objects == []
    assert report.deliveries == []
    assert len(report.directory_markers) == 1
    marker = report.directory_markers[0]
    assert marker.name == P_MARKER_KEY
    assert marker.reason

    coverage = report.coverages[0]
    assert coverage.kind == "directory_marker"
    assert coverage.real_objects == []
    assert coverage.advances_recovery is False

    state = report.completeness[P_PREFIX]["state"]
    assert state == "marker_only_completeness_not_inferred"
    assert report.completeness[P_PREFIX]["reports"] == []
    assert any("does not establish that all child" in w for w in report.warnings)
    assert store.open_log == []


def test_hierarchical_prefix_only_does_not_confirm_children(tmp_path):
    store = InMemoryReportStore({P_MARKER_KEY: [StoredVersion(P_MARKER_GEN, b"")]})
    report = run_recovery(
        store,
        ROOT,
        mode=ScopeMode.HIERARCHICAL,
        page_size=1,
        checkpoint_path=tmp_path / "hier-cp.json",
    )

    assert report.status == STATUS_COMPLETE
    assert report.opened_objects == []
    assert report.deliveries == []
    # The marker is collapsed into the P prefix entry in hierarchical mode.
    assert report.directory_markers == []
    coverage = report.coverages[0]
    assert coverage.prefixes == [P_PREFIX]
    assert coverage.objects == []
    assert coverage.kind == "prefix_only"
    assert coverage.advances_recovery is False

    state = report.completeness[P_PREFIX]["state"]
    assert state == "prefix_seen_children_unknown"
    assert any("child completeness is unknown" in w for w in report.warnings)
    assert store.open_log == []


def test_zero_byte_regular_object_is_delivery_not_marker():
    store = InMemoryReportStore({E_KEY: [StoredVersion(E_GEN, b"")]})
    page = store.list_page(QueryScope(prefix=ROOT, delimiter="/", page_size=10), None)
    assert len(page.objects) == 1
    assert is_directory_marker(page.objects[0], page.prefixes) is None

    report = run_recovery(store, ROOT, mode=ScopeMode.HIERARCHICAL, page_size=10)
    assert report.status == STATUS_COMPLETE
    assert len(report.deliveries) == 1
    assert report.deliveries[0].zero_row is True
    assert report.directory_markers == []
    assert store.open_log == [{"name": E_KEY, "generation": E_GEN, "bytes": 0}]


def test_same_generation_seen_in_two_scopes_is_published_once():
    store = InMemoryReportStore({R_KEY: [StoredVersion(R_GEN, R_BYTES)]})
    first = run_recovery(store, ROOT, mode=ScopeMode.HIERARCHICAL, page_size=10)
    assert first.status == STATUS_COMPLETE
    assert len(first.deliveries) == 1

    second = run_recovery(
        store,
        checkpoint=first.checkpoint,
        new_scope=QueryScope(prefix=ROOT, delimiter=None, page_size=10),
    )
    assert second.status == STATUS_COMPLETE
    assert len(second.deliveries) == 1
    assert second.deliveries[0].release_key == f"{R_KEY}#{R_GEN}"
    assert store.open_log == [
        {"name": R_KEY, "generation": R_GEN, "bytes": len(R_BYTES)}
    ]


def test_multiple_generations_are_distinct_releases():
    old_gen = 1999
    store = InMemoryReportStore(
        {R_KEY: [StoredVersion(old_gen, b"old"), StoredVersion(R_GEN, R_BYTES)]}
    )
    report = run_recovery(store, ROOT, mode=ScopeMode.FLAT, page_size=10)

    # Default listing exposes only the latest generation; opening it publishes
    # exactly that queried generation.
    assert [release.generation for release in report.deliveries] == [R_GEN]
    assert report.versions[R_KEY] == [R_GEN]

    old_obj = ReportObject(name=R_KEY, generation=old_gen, size=3)
    data = store.read_object(old_obj)
    assert data == b"old"
    assert store.open_log[-1] == {"name": R_KEY, "generation": old_gen, "bytes": 3}


def test_checkpoint_json_roundtrip_preserves_ledger(tmp_path):
    scenario = build_canonical_scenario()
    path = tmp_path / "cp.json"
    run_recovery(
        scenario.store,
        scenario.root_prefix,
        mode=ScopeMode.HIERARCHICAL,
        page_size=2,
        checkpoint_path=path,
    )
    checkpoint = Checkpoint.load(path)
    assert checkpoint.status == STATUS_INTERRUPTED
    assert len(checkpoint.coverages) == 1
    assert len(checkpoint.opens) == 1
    assert checkpoint.opens[0].name == E_KEY
    assert checkpoint.pending[0].credential


def test_demo_cli_self_check(capsys, tmp_path):
    from gcsfs.daily_report_recovery import main

    checkpoint = tmp_path / "demo-checkpoint.json"
    exit_code = main(["demo", "--checkpoint", str(checkpoint)])
    assert exit_code == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["status"] == STATUS_COMPLETE
    opened = {f"{o['name']}#{o['generation']}" for o in payload["opened_objects"]}
    assert opened == {f"{E_KEY}#{E_GEN}", f"{R_KEY}#{R_GEN}"}
    assert any(c["kind"] == "directory_marker" for c in payload["coverages"])
