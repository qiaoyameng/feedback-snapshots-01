"""
Local migration drill and acceptance harness.

Runs the exact scenarios from the migration brief against the real SDK
bindings and a durable SQLite ledger:

1. ``scale``  — deterministic mixed v0.3/v1 HTTP+Kafka batch (default 100k
   primary events, plus cross-binding replicas and duplicates) ingested with
   a concurrent thread pool; state is compared to an independent replay.
2. ``amplification`` — a small signed-supplement batch; persistent read
   volume of incremental review is measured against a full recomputation and
   must be <= 1/10.
3. ``crash-recovery`` — a separate worker process is killed with ``os._exit``
   at the window "new entry accepted, old entry has not seen the result";
   the parent reopens the stores, replays the outbox and redelivers the
   stream, then compares against the independent replay.
4. ``withdraw`` — an in-process injected crash at the same window followed
   by ``withdraw_new_entry``; the accepted prefix matches an independent
   replay, new v0.3 no-time arrivals stay pending (never booked today), and
   signed supplements resolve business dates.

CLI::

    python -m cloudevents.migration.drill run --events 100000
    python -m cloudevents.migration.drill crash-worker --db ... --legacy ...
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from cloudevents.migration.errors import InjectedCrash, SupplementVerificationError
from cloudevents.migration.gateway import (
    CrashHook,
    MigrationGateway,
)
from cloudevents.migration.legacy import LegacyEntryLedger
from cloudevents.migration.replay import compare_gateway_to_replay
from cloudevents.migration.review import HistoricalReview
from cloudevents.migration.scenario import (
    batch_summary,
    generate_mixed_batch,
    make_legacy_pending_wire,
    make_signed_style_supplement_time,
)
from cloudevents.migration.signing import IssuerKey, IssuerRegistry, TimeSupplement
from cloudevents.migration.wire import WireMessage, extract_identity

SRC_DIR = Path(__file__).resolve().parents[2]
DRILL_ISSUER = IssuerKey.from_secret_text(
    "gsb-time-authority", "key-2026-12", "drill-supplement-secret"
)


def _workdir(path: str | Path | None) -> Path:
    if path:
        directory = Path(path)
        directory.mkdir(parents=True, exist_ok=True)
        return directory
    return Path(tempfile.mkdtemp(prefix="gsb-migration-drill-"))


def _new_gateway(db_path: Path, legacy_path: Path, **kwargs: Any) -> MigrationGateway:
    return MigrationGateway(
        str(db_path),
        legacy=LegacyEntryLedger(str(legacy_path)),
        registry=IssuerRegistry([DRILL_ISSUER]),
        **kwargs,
    )


# ---------------------------------------------------------------------------
# Scenario 1+2: scale ingestion, replay comparison, supplements, amplification
# ---------------------------------------------------------------------------


def run_scale_scenario(
    workdir: Path, *, events: int, workers: int, supplement_count: int
) -> dict[str, Any]:
    workdir.mkdir(parents=True, exist_ok=True)
    db_path = workdir / "scale-gateway.sqlite3"
    legacy_path = workdir / "scale-legacy.sqlite3"
    for suffix in ("", "-wal", "-shm"):
        for base in (db_path, legacy_path):
            try:
                Path(str(base) + suffix).unlink()
            except FileNotFoundError:
                pass

    batch = generate_mixed_batch(events, seed=20261209)
    summary = batch_summary(batch)

    gateway = _new_gateway(db_path, legacy_path)
    started = time.perf_counter()
    results = gateway.receive_many(batch.wires, workers=workers)
    ingest_seconds = time.perf_counter() - started

    duplicate_results = sum(1 for result in results if result.duplicate)
    counts = gateway.store.counts()
    legacy_count = gateway.legacy.count()

    mismatches = compare_gateway_to_replay(gateway, gateway.legacy, batch.wires)

    facts = gateway.get_time_facts()
    pending_keys = [fact.event_key for fact in facts if fact.pending]
    supplement_keys = pending_keys[:supplement_count]

    supplements: list[TimeSupplement] = []
    for index, key in enumerate(supplement_keys):
        source, event_id = key.split("#", 1)
        supplement = TimeSupplement(
            event_source=source,
            event_id=event_id,
            time=make_signed_style_supplement_time(index, offset="+08:00"),
            issuer=DRILL_ISSUER.issuer,
            key_id=DRILL_ISSUER.key_id,
            business_date="2026-12-09",
            note="drill late credentialed business time",
        ).sign_with(DRILL_ISSUER)
        gateway.submit_supplement(supplement)
        supplements.append(supplement)

    review = HistoricalReview(gateway)
    amplification = review.amplification(supplement_keys)

    after_supplement = gateway.store.counts()
    status_dates = {
        fact.status: sum(1 for item in facts if item.status == fact.status)
        for fact in facts[:1]
    }
    final_facts = gateway.get_time_facts()
    status_counts: dict[str, int] = {}
    date_counts: dict[str, int] = {}
    for fact in final_facts:
        status_counts[fact.status] = status_counts.get(fact.status, 0) + 1
        if fact.business_date:
            date_counts[fact.business_date] = date_counts.get(fact.business_date, 0) + 1

    gateway.close()

    return {
        "name": "scale-and-amplification",
        "batch_summary": summary,
        "ingest_seconds": round(ingest_seconds, 3),
        "throughput_wires_per_second": round(
            len(batch.wires) / max(ingest_seconds, 1e-9), 1
        ),
        "result_outcomes": {
            "total": len(results),
            "duplicate": duplicate_results,
            "accepted_or_merged": len(results) - duplicate_results,
        },
        "store_counts_before_supplements": counts,
        "legacy_count": legacy_count,
        "mismatches_vs_replay_before_supplements": mismatches,
        "supplement_count": len(supplement_keys),
        "amplification": amplification,
        "status_counts_after_supplements": status_counts,
        "business_date_distribution": dict(sorted(date_counts.items())),
        "store_counts_after_supplements": after_supplement,
        "passed": (
            not mismatches
            and legacy_count == summary["unique_identities"]
            and amplification["within_one_tenth_bytes"]
            and amplification["within_one_tenth_rows"]
            and after_supplement["supplemented_events"] == len(supplement_keys)
        ),
    }


# ---------------------------------------------------------------------------
# Scenario 3: real process kill at the accept/old-seen window + recovery
# ---------------------------------------------------------------------------


def run_crash_worker(
    db_path: str, legacy_path: str, events: int, crash_at: int, seed: int, marker: str
) -> int:
    batch = generate_mixed_batch(events, seed=seed)
    gateway = MigrationGateway(
        db_path,
        legacy=LegacyEntryLedger(legacy_path),
        registry=IssuerRegistry([DRILL_ISSUER]),
        crash=CrashHook(
            action="exit",
            trigger_counts={"after_new_accepted": crash_at},
            marker_path=marker,
        ),
    )
    for wire in batch.wires:
        gateway.receive(wire)
    gateway.close()
    return 0


def run_crash_recovery_scenario(
    workdir: Path, *, events: int, crash_at: int, seed: int
) -> dict[str, Any]:
    workdir.mkdir(parents=True, exist_ok=True)
    db_path = workdir / "crash-gateway.sqlite3"
    legacy_path = workdir / "crash-legacy.sqlite3"
    marker_path = workdir / "crash-marker.json"
    for path in (db_path, legacy_path, marker_path):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    for suffix in ("-wal", "-shm"):
        for base in (db_path, legacy_path):
            try:
                Path(str(base) + suffix).unlink()
            except FileNotFoundError:
                pass

    command = [
        sys.executable,
        "-m",
        "cloudevents.migration.drill",
        "crash-worker",
        "--db",
        str(db_path),
        "--legacy-db",
        str(legacy_path),
        "--events",
        str(events),
        "--crash-at",
        str(crash_at),
        "--seed",
        str(seed),
        "--marker",
        str(marker_path),
    ]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_DIR) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )

    started = time.perf_counter()
    process = subprocess.run(
        command, env=env, capture_output=True, text=True, timeout=600
    )
    wall_seconds = time.perf_counter() - started

    marker = (
        json.loads(marker_path.read_text(encoding="utf-8"))
        if marker_path.exists()
        else None
    )

    gateway = _new_gateway(db_path, legacy_path)
    recovery_report = gateway.recover()
    batch = generate_mixed_batch(events, seed=seed)
    redeliver_results = gateway.receive_many(batch.wires, workers=4)
    second_recovery = gateway.recover()
    mismatches = compare_gateway_to_replay(gateway, gateway.legacy, batch.wires)
    final_counts = gateway.store.counts()
    legacy_count = gateway.legacy.count()
    gateway.close()

    redeliver_duplicates = sum(1 for result in redeliver_results if result.duplicate)
    passed = (
        process.returncode == 7
        and marker is not None
        and marker.get("hits") == crash_at
        and recovery_report.scanned >= 1
        and not mismatches
        and final_counts["outbox_pending"] == 0
        and legacy_count == len(batch.unique_keys)
    )
    return {
        "name": "subprocess-crash-recovery",
        "worker_returncode": process.returncode,
        "worker_stderr_tail": process.stderr[-500:],
        "wall_seconds": round(wall_seconds, 3),
        "crash_marker": marker,
        "recovery_report": recovery_report.to_dict(),
        "second_recovery": second_recovery.to_dict(),
        "redelivery": {
            "wires": len(redeliver_results),
            "duplicate_skips": redeliver_duplicates,
            "new_or_merged": len(redeliver_results) - redeliver_duplicates,
        },
        "final_counts": final_counts,
        "legacy_count": legacy_count,
        "mismatches_vs_replay": mismatches,
        "passed": passed,
    }


# ---------------------------------------------------------------------------
# Scenario 4: withdraw new entry after injected crash; legacy no-time arrivals
# stay pending; signed supplements resolve dates
# ---------------------------------------------------------------------------


def run_withdraw_scenario(
    workdir: Path, *, events: int, crash_at: int, seed: int
) -> dict[str, Any]:
    workdir.mkdir(parents=True, exist_ok=True)
    db_path = workdir / "withdraw-gateway.sqlite3"
    legacy_path = workdir / "withdraw-legacy.sqlite3"
    for suffix in ("", "-wal", "-shm"):
        for base in (db_path, legacy_path):
            try:
                Path(str(base) + suffix).unlink()
            except FileNotFoundError:
                pass

    batch = generate_mixed_batch(events, seed=seed)
    gateway = _new_gateway(db_path, legacy_path)
    crash_hook = CrashHook(
        action="raise", trigger_counts={"after_new_accepted": crash_at}
    )
    gateway.crash = crash_hook
    crashed = False
    for wire in batch.wires[: crash_at + 5]:
        try:
            gateway.receive(wire)
        except InjectedCrash as crash:
            crashed = True
            break
    gateway.close()

    reopened = _new_gateway(db_path, legacy_path)
    mode_change = reopened.withdraw_new_entry(
        reason="drill: withdraw new v1 entry", drain=True
    )
    assert reopened.mode == "legacy-v03"

    prefix = batch.wires[:crash_at]
    prefix_mismatches = compare_gateway_to_replay(reopened, reopened.legacy, prefix)

    new_pending_wires = [make_legacy_pending_wire(index) for index in range(3)]
    new_results = [reopened.receive(wire) for wire in new_pending_wires]
    new_pending_facts = [result.fact for result in new_results]
    regression_checks = [
        fact is not None and fact.pending and fact.business_date is None
        for fact in new_pending_facts
    ]
    reconstructed_times = [
        reopened.get_event(result.event_key).get_time() for result in new_results
    ]
    no_synthetic_now = all(value is None for value in reconstructed_times)
    today = time.strftime("%Y-%m-%d")
    not_booked_today = all(
        fact is not None and (fact.business_date is None or fact.business_date != today)
        for fact in new_pending_facts
    )

    pending_keys = [
        fact.event_key
        for fact in reopened.get_time_facts()
        if fact.pending
        and fact.event_key in {f"{extract_source(w)}#{extract_id(w)}" for w in prefix}
    ][:10]
    supplements: list[TimeSupplement] = []
    for index, key in enumerate(pending_keys):
        source, event_id = key.split("#", 1)
        supplement = TimeSupplement(
            event_source=source,
            event_id=event_id,
            time=f"2026-12-09T15:{index:02d}:00+08:00",
            issuer=DRILL_ISSUER.issuer,
            key_id=DRILL_ISSUER.key_id,
            business_date="2026-12-09",
        ).sign_with(DRILL_ISSUER)
        reopened.submit_supplement(supplement)
        supplements.append(supplement)

    bad_supplement = TimeSupplement(
        event_source=supplements[0].event_source if supplements else "/none",
        event_id=supplements[0].event_id if supplements else "none",
        time="2026-12-09T15:00:00+08:00",
        issuer=DRILL_ISSUER.issuer,
        key_id=DRILL_ISSUER.key_id,
        signature="deadbeef" * 8,
    )
    rejected = False
    try:
        reopened.submit_supplement(bad_supplement)
    except SupplementVerificationError:
        rejected = True

    all_wires = prefix + new_pending_wires
    final_mismatches = compare_gateway_to_replay(
        reopened, reopened.legacy, all_wires, supplements
    )
    final_counts = reopened.store.counts()
    reopened.close()

    passed = (
        crashed
        and mode_change.mode == "legacy-v03"
        and mode_change.pending_outbox == 0
        and not prefix_mismatches
        and all(regression_checks)
        and no_synthetic_now
        and not_booked_today
        and len(supplements) == len(pending_keys)
        and rejected
        and not final_mismatches
        and final_counts["outbox_pending"] == 0
    )
    return {
        "name": "withdraw-and-review",
        "crashed_at_window": crashed,
        "mode_after_withdraw": mode_change.mode,
        "withdraw_recovery": mode_change.recovery.to_dict()
        if mode_change.recovery
        else None,
        "prefix_size": len(prefix),
        "prefix_mismatches_vs_replay": prefix_mismatches,
        "new_legacy_pending": {
            "count": len(new_pending_wires),
            "all_pending_without_date": all(regression_checks),
            "reconstructed_time_none": no_synthetic_now,
            "not_booked_on_today": not_booked_today,
            "today": today,
        },
        "supplements_applied": len(supplements),
        "bad_signature_rejected": rejected,
        "final_mismatches_vs_replay": final_mismatches,
        "final_counts": final_counts,
        "passed": passed,
    }


def extract_source(wire: WireMessage) -> str:
    return extract_identity(wire)[0]


def extract_id(wire: WireMessage) -> str:
    return extract_identity(wire)[1]


# ---------------------------------------------------------------------------
# Orchestration / CLI
# ---------------------------------------------------------------------------


def run_drill(
    *,
    workdir: str | Path | None = None,
    events: int = 100_000,
    workers: int = 8,
    concurrent_events: int = 10_000,
    supplement_count: int = 50,
    crash_events: int | None = None,
    crash_at: int | None = None,
    seed: int = 20261209,
) -> dict[str, Any]:
    directory = _workdir(workdir)
    crash_events = crash_events or min(20_000, max(events // 5, 200))
    crash_at = crash_at or max(50, crash_events // 4)
    withdraw_events = min(8_000, max(events // 12, 200))
    withdraw_crash_at = max(50, withdraw_events // 4)

    report: dict[str, Any] = {
        "workdir": str(directory),
        "parameters": {
            "events": events,
            "workers": workers,
            "concurrent_events": concurrent_events,
            "supplement_count": supplement_count,
            "crash_events": crash_events,
            "crash_at": crash_at,
            "withdraw_events": withdraw_events,
            "withdraw_crash_at": withdraw_crash_at,
            "seed": seed,
        },
    }

    print(f"[drill] workdir={directory}")
    scale = run_scale_scenario(
        directory, events=events, workers=workers, supplement_count=supplement_count
    )
    report["scale"] = scale
    print(
        f"[drill] scale passed={scale['passed']} "
        f"wires={scale['batch_summary']['wires']} "
        f"throughput={scale['throughput_wires_per_second']}/s "
        f"mismatches={len(scale['mismatches_vs_replay_before_supplements'])} "
        f"byte_ratio={scale['amplification']['byte_read_ratio']:.5f}"
    )

    concurrent = run_concurrency_scenario(
        directory, events=concurrent_events, seed=seed + 1
    )
    report["concurrent"] = concurrent
    print(
        f"[drill] concurrent passed={concurrent['passed']} "
        f"wires={concurrent['wires']} workers={concurrent['workers']} "
        f"mismatches={len(concurrent['mismatches'])}"
    )

    crash = run_crash_recovery_scenario(
        directory, events=crash_events, crash_at=crash_at, seed=seed + 2
    )
    report["crash_recovery"] = crash
    print(
        f"[drill] crash-recovery passed={crash['passed']} "
        f"rc={crash['worker_returncode']} mismatches={len(crash['mismatches_vs_replay'])}"
    )

    withdraw = run_withdraw_scenario(
        directory, events=withdraw_events, crash_at=withdraw_crash_at, seed=seed + 3
    )
    report["withdraw"] = withdraw
    print(
        f"[drill] withdraw passed={withdraw['passed']} "
        f"prefix_mismatches={len(withdraw['prefix_mismatches_vs_replay'])} "
        f"final_mismatches={len(withdraw['final_mismatches_vs_replay'])}"
    )

    report["all_passed"] = all(
        scenario["passed"] for scenario in (scale, concurrent, crash, withdraw)
    )
    (directory / "drill-report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    print(f"[drill] report written to {directory / 'drill-report.json'}")
    print(f"[drill] ALL PASSED={report['all_passed']}")
    return report


def run_concurrency_scenario(
    workdir: Path, *, events: int, seed: int
) -> dict[str, Any]:
    workdir.mkdir(parents=True, exist_ok=True)
    db_path = workdir / "concurrent-gateway.sqlite3"
    legacy_path = workdir / "concurrent-legacy.sqlite3"
    for suffix in ("", "-wal", "-shm"):
        for base in (db_path, legacy_path):
            try:
                Path(str(base) + suffix).unlink()
            except FileNotFoundError:
                pass
    batch = generate_mixed_batch(events, seed=seed, cross_replicas=min(200, events))
    gateway = _new_gateway(db_path, legacy_path)
    started = time.perf_counter()
    results = gateway.receive_many(batch.wires, workers=16)
    elapsed = time.perf_counter() - started
    mismatches = compare_gateway_to_replay(gateway, gateway.legacy, batch.wires)
    counts = gateway.store.counts()
    legacy_count = gateway.legacy.count()
    gateway.close()
    return {
        "name": "concurrent-mixed-batch",
        "wires": len(batch.wires),
        "workers": 16,
        "seconds": round(elapsed, 3),
        "throughput": round(len(batch.wires) / max(elapsed, 1e-9), 1),
        "duplicate_results": sum(1 for result in results if result.duplicate),
        "counts": counts,
        "legacy_count": legacy_count,
        "mismatches": mismatches,
        "passed": not mismatches and legacy_count == len(batch.unique_keys),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m cloudevents.migration.drill")
    subparsers = parser.add_subparsers(dest="command")

    run_parser = subparsers.add_parser("run", help="run the full drill")
    run_parser.add_argument("--workdir", default=None)
    run_parser.add_argument("--events", type=int, default=100_000)
    run_parser.add_argument("--workers", type=int, default=8)
    run_parser.add_argument("--concurrent-events", type=int, default=10_000)
    run_parser.add_argument("--supplement-count", type=int, default=50)
    run_parser.add_argument("--crash-events", type=int, default=None)
    run_parser.add_argument("--crash-at", type=int, default=None)
    run_parser.add_argument("--seed", type=int, default=20261209)

    worker_parser = subparsers.add_parser("crash-worker", help=argparse.SUPPRESS)
    worker_parser.add_argument("--db", required=True)
    worker_parser.add_argument("--legacy-db", required=True)
    worker_parser.add_argument("--events", type=int, required=True)
    worker_parser.add_argument("--crash-at", type=int, required=True)
    worker_parser.add_argument("--seed", type=int, required=True)
    worker_parser.add_argument("--marker", required=True)

    args = parser.parse_args(argv)

    if args.command == "crash-worker":
        return run_crash_worker(
            args.db, args.legacy_db, args.events, args.crash_at, args.seed, args.marker
        )

    if args.command == "run" or args.command is None:
        report = run_drill(
            workdir=args.workdir,
            events=args.events,
            workers=args.workers,
            concurrent_events=args.concurrent_events,
            supplement_count=args.supplement_count,
            crash_events=args.crash_events,
            crash_at=args.crash_at,
            seed=args.seed,
        )
        return 0 if report["all_passed"] else 1

    parser.error(f"unknown command {args.command!r}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
