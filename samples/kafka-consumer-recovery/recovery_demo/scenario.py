"""Diagnostic entry points shared by the CLI and the test-suite."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

from .broker import LocalTopic, ReadMeter
from .ledger import Ledger
from .recovery import build_plans, recover, total_plan_reads
from .store import open_store
from .topic import (
    DEFAULT_EVENTS,
    HOLES,
    OFFSETS_PER_PARTITION,
    PARTITIONS,
    RECOVERY_GENERATION,
    STALE_ACK,
    STALE_ACK_CROSS_PARTITION,
    iter_messages,
)
from .worker import replay_partition, run_until_crash


class Paths:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.topic = root / "topic.db"
        self.state = root / "consumer.db"

    def reset(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        for base in (self.topic, self.state):
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.remove(str(base) + suffix)
                except FileNotFoundError:
                    pass


def populate_topic(paths: Paths) -> dict[str, Any]:
    started = time.perf_counter()
    topic = LocalTopic(paths.topic)
    try:
        for partition in range(PARTITIONS):
            for start in range(0, OFFSETS_PER_PARTITION, 1_000):
                stop = min(start + 1_000, OFFSETS_PER_PARTITION)
                for offset, message in iter_messages(partition, start, stop):
                    topic.append_message(partition, offset, message)
    finally:
        topic.close()
    elapsed = time.perf_counter() - started
    return {"messages": DEFAULT_EVENTS, "seconds": round(elapsed, 3)}


def prepare(paths: Paths) -> dict[str, Any]:
    """Build the interrupted state from the topic bytes."""
    topic = LocalTopic(paths.topic)
    conn = open_store(paths.state)
    meter = ReadMeter()
    try:
        started = time.perf_counter()
        crash = run_until_crash(conn, topic, meter)
        elapsed = time.perf_counter() - started
    finally:
        conn.close()
        topic.close()
    return {
        "crash": crash,
        "read_messages": meter.count,
        "seconds": round(elapsed, 3),
    }


def diagnose(paths: Paths) -> dict[str, Any]:
    topic = LocalTopic(paths.topic)
    conn = open_store(paths.state)
    try:
        plans = build_plans(conn, topic)
        p1 = next(p for p in plans if p.partition == 1)
        p2 = next(p for p in plans if p.partition == 2)
        before = {
            "position_ledger": _position_rows(conn),
            "legacy_max_ledger": _max_rows(conn),
            "partitions": [p.as_dict() for p in plans],
            "planned_reads": total_plan_reads(plans),
            "full_replay_reads": DEFAULT_EVENTS,
        }
        return {
            "before": before,
            "lost_ack_acceptance": _acceptance_span(conn, 1, 200),
            "in_flight": _acceptance_span(conn, 2, 150),
            "p1_confirmed_through": p1.confirmed_through,
            "p2_confirmed_through": p2.confirmed_through,
        }
    finally:
        conn.close()
        topic.close()


def _position_rows(conn: sqlite3.Connection) -> dict[str, int]:
    return {
        str(row[0]): row[1]
        for row in conn.execute("SELECT partition, contiguous FROM positions")
    }


def _max_rows(conn: sqlite3.Connection) -> dict[str, int]:
    return {
        str(row[0]): row[1]
        for row in conn.execute("SELECT partition, max_offset FROM max_ledger")
    }


def _acceptance_span(
    conn: sqlite3.Connection, partition: int, start: int
) -> dict[str, object]:
    row = conn.execute(
        """
        SELECT MIN(offset), MAX(offset), COUNT(*) FROM acceptances
        WHERE partition = ? AND offset >= ? AND offset < ?
        """,
        (partition, start, start + 100),
    ).fetchone()
    return {
        "partition": partition,
        "window": [start, start + 99],
        "min_accepted": row[0],
        "max_accepted": row[1],
        "accepted_count": row[2],
    }


def stale_ack_experiment(paths: Paths) -> dict[str, Any]:
    """Deliver a delayed ack after the recovery process exits and restarts.

    The old successor's ack is replayed into the reopened store.  It is fenced
    for its own partition, and it cannot lift another partition either.
    """
    topic = LocalTopic(paths.topic)
    conn = open_store(paths.state)
    try:
        results: dict[str, Any] = {}
        for label, partition in (
            ("own_partition", STALE_ACK["partition"]),
            ("cross_partition", STALE_ACK_CROSS_PARTITION),
        ):
            before = _position_value(conn, partition)
            before_max = _max_value(conn, partition)
            # The restarted process has already joined the group, so these
            # partitions are assigned at the new generation before the delayed
            # request from the predecessor arrives.
            topic.assign(partition, RECOVERY_GENERATION, "recovery")
            stale = Ledger(
                conn,
                topic,
                int(STALE_ACK["generation"]),
                str(STALE_ACK["worker"]),
            )
            try:
                stale.acknowledge(
                    partition, int(STALE_ACK["offset"]), int(STALE_ACK["generation"])
                )
                outcome = "redelivered"
            except Exception as exc:  # FencedError
                outcome = type(exc).__name__
            after = _position_value(conn, partition)
            after_max = _max_value(conn, partition)
            # The buggy ledger follows max only, so a delayed offset from a
            # stale generation lifts the partition even when the request is
            # fenced by the real position credential.
            buggy_ledger = Ledger(
                conn,
                topic,
                int(STALE_ACK["generation"]),
                str(STALE_ACK["worker"]),
            )
            buggy_ledger.legacy_ack_max(
                partition,
                int(STALE_ACK["offset"]),
                int(STALE_ACK["generation"]),
            )
            buggy_after = _max_value(conn, partition)
            results[label] = {
                "partition": partition,
                "requested_offset": STALE_ACK["offset"],
                "generation": STALE_ACK["generation"],
                "outcome": outcome,
                "position_before": before,
                "position_after": after,
                "legacy_max_before": before_max,
                "legacy_max_after_before_replay": after_max,
                "legacy_max_after_replay": buggy_after,
                "legacy_would_lift": buggy_after != after_max,
            }
        return results
    finally:
        conn.close()
        topic.close()


def _position_value(conn: sqlite3.Connection, partition: int) -> int | None:
    row = conn.execute(
        "SELECT contiguous FROM positions WHERE partition = ?", (partition,)
    ).fetchone()
    return None if row is None else int(row[0])


def _max_value(conn: sqlite3.Connection, partition: int) -> int | None:
    row = conn.execute(
        "SELECT max_offset FROM max_ledger WHERE partition = ?", (partition,)
    ).fetchone()
    return None if row is None else int(row[0])


def recover_after_restart(paths: Paths) -> dict[str, Any]:
    """Open fresh connections (as a new process would) and recover."""
    topic = LocalTopic(paths.topic)
    conn = open_store(paths.state)
    meter = ReadMeter()
    try:
        started = time.perf_counter()
        result = recover(conn, topic, RECOVERY_GENERATION, meter)
        elapsed = time.perf_counter() - started
        plans = build_plans(conn, topic)
        return {
            "seconds": round(elapsed, 3),
            "reads": meter.as_dict(),
            "planned_reads": total_plan_reads(plans),
            "plans_before": result["plans"],
            "partitions": [p.as_dict() for p in plans],
        }
    finally:
        conn.close()
        topic.close()


def verify_against_full_replay(paths: Paths) -> dict[str, Any]:
    """Compare recovered state with a from-scratch full replay."""
    topic = LocalTopic(paths.topic)
    recovered = open_store(paths.state)
    baseline_path = paths.root / "baseline.db"
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(str(baseline_path) + suffix)
        except FileNotFoundError:
            pass
    baseline = open_store(baseline_path)
    try:
        meter = ReadMeter()
        started = time.perf_counter()
        # The baseline is an uninterrupted replay by a fresh consumer that
        # has joined at the newest assignment generation, so it is not fenced
        # by the historical generations left in the simulation.
        for partition in range(PARTITIONS):
            replay_partition(
                baseline,
                topic,
                partition,
                0,
                OFFSETS_PER_PARTITION,
                meter,
                generation=RECOVERY_GENERATION,
            )
        full_seconds = time.perf_counter() - started

        recovered_summary = _state_summary(recovered)
        baseline_summary = _state_summary(baseline)
        mismatches = _diff(recovered, baseline)
        holes = {
            str(p): [v.start, v.stop - 1] for p, v in HOLES.items()
        }
        return {
            "baseline_reads": meter.as_dict(),
            "baseline_seconds": round(full_seconds, 3),
            "identical": not mismatches,
            "mismatches": mismatches,
            "recovered": recovered_summary,
            "baseline": baseline_summary,
            "expected_holes": holes,
            "per_partition": _per_partition(recovered, baseline),
        }
    finally:
        baseline.close()
        recovered.close()
        topic.close()


def _state_summary(conn: sqlite3.Connection) -> dict[str, Any]:
    acc = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT event_id) FROM acceptances"
    ).fetchone()
    business = conn.execute(
        "SELECT COUNT(*), SUM(amount) FROM business"
    ).fetchone()
    rej = conn.execute("SELECT COUNT(*) FROM rejections").fetchone()
    pos = conn.execute(
        "SELECT MIN(contiguous), MAX(contiguous), SUM(contiguous + 1) FROM positions"
    ).fetchone()
    return {
        "acceptances": acc[0],
        "unique_event_ids": acc[1],
        "business_rows": business[0],
        "business_amount_sum": business[1],
        "rejections": rej[0],
        "position_min": pos[0],
        "position_max": pos[1],
        "confirmed_total": pos[2],
    }


def _diff(recovered: sqlite3.Connection, baseline: sqlite3.Connection) -> list[str]:
    issues: list[str] = []
    rec_acc = set(_rows(recovered, "SELECT partition, offset, event_id, digest FROM acceptances"))
    base_acc = set(_rows(baseline, "SELECT partition, offset, event_id, digest FROM acceptances"))
    if rec_acc != base_acc:
        only_rec = rec_acc - base_acc
        only_base = base_acc - rec_acc
        if only_rec:
            issues.append(f"acceptance extra in recovered: {len(only_rec)}")
        if only_base:
            issues.append(f"acceptance missing in recovered: {len(only_base)}")
    rec_biz = set(_rows(recovered, "SELECT bizkey, event_id, revision, amount FROM business"))
    base_biz = set(_rows(baseline, "SELECT bizkey, event_id, revision, amount FROM business"))
    if rec_biz != base_biz:
        issues.append(
            f"business table differs from full replay: "
            f"{len(rec_biz ^ base_biz)} row(s)"
        )
    rec_rej = set(_rows(recovered, "SELECT partition, offset, event_id FROM rejections"))
    base_rej = set(_rows(baseline, "SELECT partition, offset, event_id FROM rejections"))
    if rec_rej != base_rej:
        issues.append("rejection table differs from full replay")
    rec_pos = set(_rows(recovered, "SELECT partition, contiguous FROM positions"))
    base_pos = set(_rows(baseline, "SELECT partition, contiguous FROM positions"))
    if rec_pos != base_pos:
        issues.append("confirmed ranges differ from full replay")
    return issues


def _rows(conn: sqlite3.Connection, sql: str) -> list[tuple[Any, ...]]:
    return [tuple(row) for row in conn.execute(sql)]


def _per_partition(recovered: sqlite3.Connection, baseline: sqlite3.Connection) -> list[dict[str, Any]]:
    rec = {r[0]: r[1] for r in recovered.execute("SELECT partition, contiguous FROM positions")}
    base = {r[0]: r[1] for r in baseline.execute("SELECT partition, contiguous FROM positions")}
    holes = {p: v for p, v in HOLES.items()}
    out = []
    for partition in range(PARTITIONS):
        out.append(
            {
                "partition": partition,
                "confirmed_through": rec.get(partition),
                "full_replay_through": base.get(partition),
                "nearest_hole": (
                    [holes[partition].start, holes[partition].stop - 1]
                    if partition in holes
                    else None
                ),
                "match": rec.get(partition) == base.get(partition),
            }
        )
    return out


def authoritative_correction(paths: Paths) -> dict[str, Any]:
    conn = open_store(paths.state)
    baseline = open_store(paths.root / "baseline.db")
    try:
        def snapshot(store: sqlite3.Connection) -> dict[str, Any]:
            rows = {
                row[0]: {
                    "event_id": row[1],
                    "revision": row[2],
                    "amount": row[3],
                    "basedon": row[4],
                }
                for row in store.execute(
                    "SELECT bizkey, event_id, revision, amount, basedon FROM business"
                )
            }
            rejections = [
                {
                    "partition": r[0],
                    "offset": r[1],
                    "bizkey": r[3],
                    "reason": r[4],
                }
                for r in store.execute(
                    "SELECT partition, offset, event_id, bizkey, reason FROM rejections"
                )
            ]
            return {"business": rows, "rejections": rejections}

        return {"recovered": snapshot(conn), "baseline": snapshot(baseline)}
    finally:
        baseline.close()
        conn.close()


def run_all(paths: Paths) -> dict[str, Any]:
    paths.reset()
    report: dict[str, Any] = {}
    report["populate"] = populate_topic(paths)
    report["prepare"] = prepare(paths)
    # The delayed acknowledgement arrives after the process restart, before
    # recovery has filled the holes.
    report["diagnose"] = diagnose(paths)
    report["stale_ack"] = stale_ack_experiment(paths)
    report["recover"] = recover_after_restart(paths)
    report["verify"] = verify_against_full_replay(paths)
    report["correction"] = authoritative_correction(paths)
    report["final_diagnose"] = diagnose(paths)
    report["_report_digest"] = hashlib.sha256(
        json.dumps(report, sort_keys=True, default=str).encode()
    ).hexdigest()[:16]
    return report


def recover_only(paths: Paths) -> dict[str, Any]:
    """Reopen both databases and recover, as the second process does."""
    report: dict[str, Any] = {}
    report["diagnose"] = diagnose(paths)
    report["stale_ack"] = stale_ack_experiment(paths)
    report["recover"] = recover_after_restart(paths)
    report["verify"] = verify_against_full_replay(paths)
    report["correction"] = authoritative_correction(paths)
    report["final_diagnose"] = diagnose(paths)
    report["_report_digest"] = hashlib.sha256(
        json.dumps(report, sort_keys=True, default=str).encode()
    ).hexdigest()[:16]
    return report
