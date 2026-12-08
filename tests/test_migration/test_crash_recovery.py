"""Crash-window consistency and recovery against an independent replay."""

from cloudevents.migration.drill import run_crash_recovery_scenario
from cloudevents.migration.errors import InjectedCrash
from cloudevents.migration.gateway import CrashHook, MigrationGateway
from cloudevents.migration.legacy import LegacyEntryLedger
from cloudevents.migration.replay import compare_gateway_to_replay
from cloudevents.migration.scenario import generate_mixed_batch
from cloudevents.migration.signing import IssuerRegistry


def _open_gateway(db_path, legacy_path, registry=None, crash=None):
    return MigrationGateway(
        str(db_path),
        legacy=LegacyEntryLedger(str(legacy_path)),
        registry=registry or IssuerRegistry(),
        crash=crash,
    )


def test_in_process_crash_between_new_accept_and_old_seen_then_recover(
    tmp_path,
) -> None:
    db_path = tmp_path / "gw.sqlite3"
    legacy_path = tmp_path / "legacy.sqlite3"
    batch = generate_mixed_batch(500, seed=501, cross_replicas=60)

    crashed_gateway = _open_gateway(db_path, legacy_path)
    crashed_gateway.crash = CrashHook(
        action="raise", trigger_counts={"after_new_accepted": 120}
    )
    crashed = False
    for wire in batch.wires:
        try:
            crashed_gateway.receive(wire)
        except InjectedCrash:
            crashed = True
            break
    assert crashed is True
    crashed_gateway.close()

    recovered = _open_gateway(db_path, legacy_path)
    report = recovered.recover()
    assert report.scanned >= 1
    assert report.failed == 0
    assert recovered.store.count_outbox("PENDING") == 0

    redelivery = recovered.receive_many(batch.wires, workers=4)
    duplicates = sum(1 for result in redelivery if result.duplicate)
    assert duplicates > 0

    second_report = recovered.recover()
    assert second_report.failed == 0

    mismatches = compare_gateway_to_replay(recovered, recovered.legacy, batch.wires)
    assert mismatches == [], mismatches
    assert recovered.legacy.count() == len(batch.unique_keys)
    assert recovered.store.count_outbox("PENDING") == 0
    recovered.close()


def test_recovery_is_idempotent_when_old_apply_already_happened(tmp_path) -> None:
    db_path = tmp_path / "gw.sqlite3"
    legacy_path = tmp_path / "legacy.sqlite3"
    gateway = _open_gateway(db_path, legacy_path)
    batch = generate_mixed_batch(80, seed=502, cross_replicas=10)
    gateway.receive_many(batch.wires)
    gateway.close()

    reopened = _open_gateway(db_path, legacy_path)
    first = reopened.recover()
    second = reopened.recover()
    assert first.scanned == 0
    assert second.scanned == 0
    mismatches = compare_gateway_to_replay(reopened, reopened.legacy, batch.wires)
    assert mismatches == [], mismatches
    reopened.close()


def test_real_subprocess_kill_at_crash_window_recovers(tmp_path) -> None:
    report = run_crash_recovery_scenario(
        tmp_path / "crash", events=120, crash_at=25, seed=503
    )
    assert report["passed"] is True, report
    assert report["worker_returncode"] == 7
    assert report["crash_marker"]["hits"] == 25
    assert report["mismatches_vs_replay"] == []
    assert report["final_counts"]["outbox_pending"] == 0
    assert report["legacy_count"] == report["final_counts"]["events"]
