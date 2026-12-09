"""Executable specification of the rename / dual-listener fact-table scenario.

Running ``python -m fact_table.scenario`` exercises the full story from the
task brief without a live MongoDB server:

1. An old collection generation is watched by a collection listener and a
   database listener.
2. The collection is renamed: the collection watch receives ``invalidate``;
   the database watch receives ``rename`` and the lineage continues at the
   destination.
3. The old name is reused by a new ingestion line: a new lineage/generation
   appears (``born_via="name_reuse"``).
4. Both listeners deliver the same original event for a generation; the fact
   table confirms it once.  Identical-content records from the two generations
   remain two facts.
5. A process exit is simulated by closing and reopening the durable ledger;
   recovery resumes from the last *committed* checkpoint and re-reads only the
   small unconfirmed tail (well under 10% of a full replay).
6. A 120,000-event dual-path run with one gated listener proves the other path
   still lands its gap-free events in seconds.

The module also contains a small ``legacy`` reproduction of the two original
failure modes (content-only merging and checkpointing the empty-batch head),
used as a contrast and as executable documentation of the root cause.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
from dataclasses import asdict, dataclass, field
from typing import Any

from .ledger import FactTable
from .runner import WatchRunner, WatchSpec, drain_stream
from .sources import DelayGate, ScriptedChangeLog, make_change

OLD_DB = "ingest"
OLD_COLL = "raw_events"
RENAMED_COLL = "raw_events_v2"
NEW_COLL = "raw_events"
SHARED_PAYLOAD = {"_id": "same-content-key", "body": "identical-record", "schema": 1}
SHARED_DOC_KEY = {"_id": "same-content-key"}


@dataclass
class RecoveryReport:
    total_events: int
    confirmed_before_crash: int
    reread_events: int
    reread_ratio: float
    gap_origin_id: str
    gap_recovered: bool
    final_fact_count: int
    all_origins_confirmed: bool
    state_dir: str

    def passes(self) -> bool:
        return (
            self.gap_recovered
            and self.all_origins_confirmed
            and self.final_fact_count == self.total_events
            and self.reread_ratio < 0.1
        )


@dataclass
class NarrativeReport:
    ok: bool
    source_business_events: int
    fact_count: int
    expected_fact_count: int
    total_delivery_rows: int
    facts_with_two_deliveries: int
    lineage_count: int
    generation_births: list[str]
    watcher_states: dict[str, str]
    invalid_credential_ranges: int
    twin_old_fact_key: str | None
    twin_new_fact_key: str | None
    twins_have_distinct_facts: bool
    same_origin_confirmed_once: bool
    durable_reopen_count: int
    checks: dict[str, bool] = field(default_factory=dict)
    recovery: RecoveryReport | None = None
    performance: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# Scenario log construction
# ---------------------------------------------------------------------------


def build_narrative_log(
    *, old_count: int = 60_000, continuation_count: int = 30_000, new_count: int = 30_000
) -> ScriptedChangeLog:
    """Build the scripted source for the full rename-and-reuse story.

    Counts are business events and sum to 120,000 by default.  Control events
    (rename/invalidate/create) add a handful of extra entries.
    """
    log = ScriptedChangeLog()
    seq = 0

    def next_seq() -> int:
        nonlocal seq
        seq += 1
        return seq

    gap_origin = "old-instance-gap"
    gap_index = max(1, old_count - 250)

    for index in range(1, old_count + 1):
        current = next_seq()
        origin = gap_origin if index == gap_index else f"old-{index:06d}"
        log.add(
            make_change(
                current,
                "insert",
                db=OLD_DB,
                coll=OLD_COLL,
                document_key={"_id": f"old-{index:06d}"},
                full_document={"_id": f"old-{index:06d}", "phase": "old", "index": index},
                origin_id=origin,
            )
        )

    rename_seq = next_seq()
    log.add(
        make_change(
            rename_seq,
            "rename",
            db=OLD_DB,
            coll=OLD_COLL,
            to={"db": OLD_DB, "coll": RENAMED_COLL},
            origin_id="rename-old-to-v2",
            audience=("db-watch",),
        )
    )

    invalidate_seq = next_seq()
    log.add(
        make_change(
            invalidate_seq,
            "invalidate",
            db=OLD_DB,
            coll=None,
            origin_id="invalidate-coll-old",
            audience=("coll-old",),
        )
    )

    twin_old_index = continuation_count // 2
    for index in range(1, continuation_count + 1):
        current = next_seq()
        if index == twin_old_index:
            log.add(
                make_change(
                    current,
                    "insert",
                    db=OLD_DB,
                    coll=RENAMED_COLL,
                    document_key=dict(SHARED_DOC_KEY),
                    full_document=dict(SHARED_PAYLOAD),
                    origin_id="dup-old-origin",
                )
            )
        else:
            log.add(
                make_change(
                    current,
                    "insert",
                    db=OLD_DB,
                    coll=RENAMED_COLL,
                    document_key={"_id": f"cont-{index:06d}"},
                    full_document={
                        "_id": f"cont-{index:06d}",
                        "phase": "continued",
                        "index": index,
                    },
                    origin_id=f"cont-{index:06d}",
                )
            )

    create_seq = next_seq()
    log.add(
        make_change(
            create_seq,
            "create",
            db=OLD_DB,
            coll=NEW_COLL,
            origin_id="create-reused-old-name",
            audience=("db-watch", "coll-new"),
        )
    )

    twin_new_index = new_count // 2
    for index in range(1, new_count + 1):
        current = next_seq()
        if index == twin_new_index:
            log.add(
                make_change(
                    current,
                    "insert",
                    db=OLD_DB,
                    coll=NEW_COLL,
                    document_key=dict(SHARED_DOC_KEY),
                    full_document=dict(SHARED_PAYLOAD),
                    origin_id="dup-new-origin",
                )
            )
        else:
            log.add(
                make_change(
                    current,
                    "insert",
                    db=OLD_DB,
                    coll=NEW_COLL,
                    document_key={"_id": f"new-{index:06d}"},
                    full_document={"_id": f"new-{index:06d}", "phase": "new-reuse", "index": index},
                    origin_id=f"new-{index:06d}",
                )
            )

    return log


# ---------------------------------------------------------------------------
# Narrative run
# ---------------------------------------------------------------------------


def _drain_coll_old_until_invalidated(table: FactTable, log: ScriptedChangeLog) -> None:
    """Drain the doomed collection watch; stop at its invalidate event."""
    stream = log.open_stream("coll-old", db=OLD_DB, coll=OLD_COLL)
    pending: list[dict[str, Any]] = []
    batch_size = 2000

    def flush() -> None:
        nonlocal pending
        if pending:
            table.apply_batch(pending, watcher_id="coll-old")
            pending = []

    while True:
        event = stream.try_next()
        if event is None:
            if stream.exhausted:
                break
            continue
        pending.append(event)
        if event.get("operationType") == "invalidate":
            flush()
            break
        if len(pending) >= batch_size:
            flush()
    flush()
    stream.close()


def run_narrative(
    state_dir: str | os.PathLike[str] | None = None,
    *,
    old_count: int = 60_000,
    continuation_count: int = 30_000,
    new_count: int = 30_000,
    run_recovery: bool = True,
    run_performance: bool = True,
    recovery_total: int = 120_000,
    recovery_confirmed: int = 117_000,
) -> NarrativeReport:
    own_state = state_dir is None
    state_dir = state_dir or tempfile.mkdtemp(prefix="fact-table-narrative-")
    os.makedirs(state_dir, exist_ok=True)

    log = build_narrative_log(
        old_count=old_count,
        continuation_count=continuation_count,
        new_count=new_count,
    )
    business_total = old_count + continuation_count + new_count

    table = FactTable(path=os.path.join(state_dir, "narrative.sqlite3"))
    table.register_watcher("coll-old", kind="collection", db=OLD_DB, coll=OLD_COLL)
    table.register_watcher("db-watch", kind="database", db=OLD_DB)

    # Phase 1: the original collection listener consumes the old generation and
    # receives invalidate when the rename lands.
    _drain_coll_old_until_invalidated(table, log)

    # Phase 2: the database listener sees everything in global order, including
    # the rename that continues the old lineage and the recycled-name creation.
    db_stream = log.open_stream("db-watch", db=OLD_DB, database_watch=True)
    drain_stream(table, "db-watch", db_stream, batch_size=2000)

    # Phase 3: follow the rename with a collection watch on the destination.
    rename_checkpoint = table.checkpoint("db-watch")
    rename_token = None
    for transition in table.transitions(kind="rename"):
        rename_token = {"_data": transition["token"]} if transition["token"] else None
        break
    coll_v2_stream = log.open_stream(
        "coll-v2",
        db=OLD_DB,
        coll=RENAMED_COLL,
        resume_after=rename_token or rename_checkpoint,
    )
    table.register_watcher("coll-v2", kind="collection", db=OLD_DB, coll=RENAMED_COLL)
    drain_stream(table, "coll-v2", coll_v2_stream, batch_size=2000)

    # Phase 4: the new line using the recycled name gets its own collection watch.
    table.register_watcher("coll-new", kind="collection", db=OLD_DB, coll=NEW_COLL)
    create_transition = None
    for transition in table.transitions(kind="source_first_seen"):
        if transition["new_coll"] is None and transition["old_coll"] == NEW_COLL:
            create_transition = transition
            break
    new_resume = None
    if create_transition is not None and create_transition["token"]:
        new_resume = {"_data": create_transition["token"]}
    coll_new_stream = log.open_stream("coll-new", db=OLD_DB, coll=NEW_COLL, resume_after=new_resume)
    drain_stream(table, "coll-new", coll_new_stream, batch_size=2000)

    stats = table.stats()
    twin_old = table.facts(origin_id="dup-old-origin")
    twin_new = table.facts(origin_id="dup-new-origin")
    twin_old_fact = twin_old[0] if twin_old else None
    twin_new_fact = twin_new[0] if twin_new else None

    facts_with_two = table.store.query_one(
        "SELECT COUNT(*) AS n FROM facts WHERE delivery_count = 2"
    )
    delivery_rows = table.store.query_one("SELECT COUNT(*) AS n FROM fact_deliveries")

    watcher_states = {row["watcher_id"]: row["status"] for row in table.watchers()}
    births = [f"{row['db']}.{row['coll']}:{row['born_via']}" for row in table.generations()]
    invalid_ranges = table.credential_ranges()

    checks: dict[str, bool] = {}
    checks["fact_count_matches_distinct_origins"] = stats["facts"] == business_total
    checks["each_source_event_delivered_twice"] = int(delivery_rows["n"]) == business_total * 2
    checks["every_fact_confirmed_from_two_watchers"] = int(facts_with_two["n"]) == business_total
    checks["two_lineages_distinguished"] = stats["lineages"] == 2
    checks["three_generations_tracked"] = stats["generations"] == 3
    checks["rename_continuation_birth"] = any(
        row["born_via"] == "rename_continuation" for row in table.generations()
    )
    checks["name_reuse_birth"] = any(row["born_via"] == "name_reuse" for row in table.generations())
    checks["old_collection_watch_invalidated"] = watcher_states.get("coll-old") == "invalidated"
    checks["invalid_credential_range_recorded"] = len(invalid_ranges) >= 1
    checks["twin_records_are_distinct_facts"] = bool(
        twin_old_fact and twin_new_fact and twin_old_fact["fact_key"] != twin_new_fact["fact_key"]
    )
    checks["twin_payloads_identical"] = bool(
        twin_old_fact and twin_new_fact and twin_old_fact["payload"] == twin_new_fact["payload"]
    )
    checks["same_origin_single_confirmation"] = bool(
        twin_old_fact
        and twin_old_fact["delivery_count"] == 2
        and len(twin_old) == 1
        and twin_new_fact["delivery_count"] == 2
        and len(twin_new) == 1
    )
    checks["reused_name_keeps_two_generations"] = (
        table.fact_count(db=OLD_DB, coll=OLD_COLL) == old_count + new_count
        and table.fact_count(lineage_id=twin_new_fact["lineage_id"]) == new_count
        and table.fact_count(lineage_id=twin_old_fact["lineage_id"])
        == old_count + continuation_count
        if twin_old_fact and twin_new_fact
        else False
    )

    table.close()

    # Reopen the durable ledger as a new process would and verify evidence survives.
    reopened = FactTable(path=os.path.join(state_dir, "narrative.sqlite3"))
    durable_count = reopened.fact_count()
    checks["durable_reopen_preserves_facts"] = durable_count == business_total
    reopened.close()

    recovery_report = None
    if run_recovery:
        recovery_report = run_recovery_demo(
            os.path.join(state_dir, "recovery"),
            total=recovery_total,
            confirmed=recovery_confirmed,
        )
        checks["recovery_gap_closed"] = recovery_report.gap_recovered
        checks["recovery_reread_below_ten_percent"] = recovery_report.reread_ratio < 0.1

    performance_report = None
    if run_performance:
        performance_report = run_performance_demo(
            os.path.join(state_dir, "performance"),
            event_count=120_000 if old_count >= 60_000 else 6_000,
        )
        checks["performance_120k_engine_fast"] = performance_report["engine_seconds"] < 30
        checks["performance_fast_path_seconds"] = performance_report["fast_path_seconds"] < 20

    ok = all(checks.values())
    report = NarrativeReport(
        ok=ok,
        source_business_events=business_total,
        fact_count=stats["facts"],
        expected_fact_count=business_total,
        total_delivery_rows=int(delivery_rows["n"]),
        facts_with_two_deliveries=int(facts_with_two["n"]),
        lineage_count=stats["lineages"],
        generation_births=births,
        watcher_states=watcher_states,
        invalid_credential_ranges=len(invalid_ranges),
        twin_old_fact_key=twin_old_fact["fact_key"] if twin_old_fact else None,
        twin_new_fact_key=twin_new_fact["fact_key"] if twin_new_fact else None,
        twins_have_distinct_facts=checks["twin_records_are_distinct_facts"],
        same_origin_confirmed_once=checks["same_origin_single_confirmation"],
        durable_reopen_count=durable_count,
        checks=checks,
        recovery=recovery_report,
        performance=performance_report,
    )
    if own_state:
        shutil.rmtree(state_dir, ignore_errors=True)
    return report


# ---------------------------------------------------------------------------
# Crash recovery with bounded re-read
# ---------------------------------------------------------------------------


def build_recovery_log(total: int, gap_origin: str = "old-instance-gap") -> ScriptedChangeLog:
    log = ScriptedChangeLog()
    gap_index = total - 999  # inside the unconfirmed tail by default
    for index in range(1, total + 1):
        origin = gap_origin if index == gap_index else f"rec-{index:06d}"
        log.add(
            make_change(
                index,
                "insert",
                db="ingest",
                coll="old_instance",
                document_key={"_id": index},
                full_document={"_id": index, "value": f"event-{index}"},
                origin_id=origin,
            )
        )
    return log


def run_recovery_demo(
    state_dir: str | os.PathLike[str],
    *,
    total: int = 120_000,
    confirmed: int = 117_000,
    gap_origin_id: str = "old-instance-gap",
) -> RecoveryReport:
    os.makedirs(state_dir, exist_ok=True)
    db_path = os.path.join(state_dir, "recovery.sqlite3")
    log = build_recovery_log(total, gap_origin_id)

    # First process run: commit exactly the first ``confirmed`` events in
    # batches, then exit (close) while the tail — including the gap event —
    # has never been applied.
    table = FactTable(path=db_path)
    batch_size = 2_000
    first = [log.entries[i] for i in range(confirmed)]
    for start in range(0, len(first), batch_size):
        table.apply_batch(first[start : start + batch_size], watcher_id="coll")
    checkpoint = table.checkpoint("coll")
    checkpoint_token = (
        {"_data": checkpoint["confirmed_token"]}
        if checkpoint and checkpoint["confirmed_token"]
        else None
    )
    table.close()

    # New process: reopen durable evidence and resume from the confirmed token.
    reopened = FactTable(path=db_path)
    recovery_stream = log.open_stream(
        "coll",
        db="ingest",
        coll="old_instance",
        resume_after=checkpoint_token,
    )
    reread_before = recovery_stream.emitted
    drain_stream(reopened, "coll", recovery_stream, batch_size=batch_size)
    reread_events = recovery_stream.emitted - reread_before

    gap_facts = reopened.facts(origin_id=gap_origin_id)
    final_count = reopened.fact_count()
    all_origins = reopened.fact_count() == total
    gap_recovered = len(gap_facts) == 1 and gap_facts[0]["payload"].get("value") == (
        f"event-{total - 999}"
    )
    reopened.close()

    ratio = reread_events / total if total else 0.0
    return RecoveryReport(
        total_events=total,
        confirmed_before_crash=confirmed,
        reread_events=reread_events,
        reread_ratio=ratio,
        gap_origin_id=gap_origin_id,
        gap_recovered=gap_recovered,
        final_fact_count=final_count,
        all_origins_confirmed=all_origins,
        state_dir=str(state_dir),
    )


# ---------------------------------------------------------------------------
# Throughput and delayed-listener independence
# ---------------------------------------------------------------------------


def run_performance_demo(
    state_dir: str | os.PathLike[str] | None = None,
    *,
    event_count: int = 120_000,
    slow_count: int = 200,
    gate_delay_seconds: float = 0.5,
) -> dict[str, Any]:
    own_state = state_dir is None
    state_dir = state_dir or tempfile.mkdtemp(prefix="fact-table-perf-")
    os.makedirs(state_dir, exist_ok=True)

    engine_table = FactTable(path=os.path.join(state_dir, "engine.sqlite3"))
    engine_log = ScriptedChangeLog()
    for index in range(1, event_count + 1):
        engine_log.add(
            make_change(
                index,
                "insert",
                db="perf",
                coll="throughput",
                document_key={"_id": index},
                full_document={"_id": index, "i": index},
                origin_id=f"perf-{index:06d}",
            )
        )
    started = time.perf_counter()
    batch_size = 4_000
    entries = engine_log.entries
    for start in range(0, len(entries), batch_size):
        engine_table.apply_batch(entries[start : start + batch_size], watcher_id="engine")
    engine_seconds = time.perf_counter() - started
    engine_count = engine_table.fact_count(coll="throughput")
    engine_table.close()

    # Dual-path run: the fast listener carries 120k gap-free events while the
    # slow listener's gate is closed for a short window.
    dual_table = FactTable(path=os.path.join(state_dir, "dual.sqlite3"))
    fast_log = ScriptedChangeLog()
    for index in range(1, event_count + 1):
        fast_log.add(
            make_change(
                index,
                "insert",
                db="dual",
                coll="fast_line",
                document_key={"_id": f"f-{index}"},
                full_document={"_id": f"f-{index}", "i": index},
                origin_id=f"fast-{index:06d}",
            )
        )
    slow_log = ScriptedChangeLog()
    for index in range(1, slow_count + 1):
        slow_log.add(
            make_change(
                event_count + index,
                "insert",
                db="dual",
                coll="slow_line",
                document_key={"_id": f"s-{index}"},
                full_document={"_id": f"s-{index}", "i": index},
                origin_id=f"slow-{index:06d}",
            )
        )
    gate = DelayGate(delay_seconds=gate_delay_seconds)
    fast_stream = fast_log.open_stream("fast-w", db="dual", coll="fast_line")
    slow_stream = slow_log.open_stream("slow-w", db="dual", coll="slow_line", gate=gate)

    runner = WatchRunner(
        dual_table,
        [
            WatchSpec(
                "fast-w",
                fast_stream,
                kind="collection",
                db="dual",
                coll="fast_line",
                batch_size=4_000,
                poll_interval=0.001,
            ),
            WatchSpec(
                "slow-w",
                slow_stream,
                kind="collection",
                db="dual",
                coll="slow_line",
                batch_size=500,
                poll_interval=0.001,
            ),
        ],
    )
    runner.start()
    start_clock = time.perf_counter()
    fast_seconds: float | None = None
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if dual_table.fact_count(coll="fast_line") == event_count:
            fast_seconds = time.perf_counter() - start_clock
            break
        time.sleep(0.01)
    gate.release()
    drained = runner.wait_drained(timeout=60)
    runner.stop(join_timeout=10)
    fast_count = dual_table.fact_count(coll="fast_line")
    slow_count_confirmed = dual_table.fact_count(coll="slow_line")
    stats = runner.stats()
    dual_table.close()

    if own_state:
        shutil.rmtree(state_dir, ignore_errors=True)

    return {
        "event_count": event_count,
        "engine_seconds": round(engine_seconds, 3),
        "engine_rate_per_second": round(engine_count / engine_seconds, 1)
        if engine_seconds
        else None,
        "engine_fact_count": engine_count,
        "fast_path_seconds": round(fast_seconds, 3) if fast_seconds is not None else None,
        "fast_fact_count": fast_count,
        "slow_fact_count": slow_count_confirmed,
        "slow_worker_finished": stats["slow-w"].finished,
        "runner_drained": drained,
    }


# ---------------------------------------------------------------------------
# Legacy failure reproduction (contrast)
# ---------------------------------------------------------------------------


def legacy_failure_demo() -> dict[str, Any]:
    """Reproduce the two old-table defects on a tiny scripted scenario.

    The legacy table keys facts by payload content (so the two generations with
    identical records merge into one) and checkpoints the stream head advanced
    by an empty batch instead of the last durably committed fact (so the one
    old-instance change still in flight is skipped after reopen).
    """

    class LegacyFactTable:
        def __init__(self) -> None:
            self.content_keys: set[str] = set()
            self.facts: list[dict[str, Any]] = []
            self.checkpoint_seq: int | None = None

        def apply(self, event: dict[str, Any]) -> bool:
            content = json.dumps(event.get("fullDocument"), sort_keys=True, default=str)
            if content in self.content_keys:
                return False
            self.content_keys.add(content)
            self.facts.append(event)
            return True

        def checkpoint_head(self, head_seq: int) -> None:
            self.checkpoint_seq = head_seq

    legacy = LegacyFactTable()
    old_generation_record = {
        "seq": 1,
        "operationType": "insert",
        "ns": {"db": "ingest", "coll": RENAMED_COLL},
        "fullDocument": dict(SHARED_PAYLOAD),
    }
    new_generation_record = {
        "seq": 2,
        "operationType": "insert",
        "ns": {"db": "ingest", "coll": NEW_COLL},
        "fullDocument": dict(SHARED_PAYLOAD),
    }
    first_confirmed = legacy.apply(old_generation_record)
    merged_duplicate = legacy.apply(new_generation_record)

    gap_event = {
        "seq": 10,
        "operationType": "insert",
        "ns": {"db": "ingest", "coll": "old_instance"},
        "fullDocument": {"_id": "old-gap", "value": "missing-after-reopen"},
    }
    # The gap change is pulled but its fact commit has not happened when the
    # process exits; an empty batch has already moved the source head to seq 10.
    legacy.checkpoint_head(10)

    # Reopen and resume from the persisted (head) checkpoint: nothing is re-read.
    reread = [event for event in [gap_event] if int(event["seq"]) > (legacy.checkpoint_seq or 0)]
    gap_present = any(fact["fullDocument"].get("_id") == "old-gap" for fact in legacy.facts)
    gap_lost = not gap_present and len(reread) == 0

    return {
        "first_generation_confirmed": first_confirmed,
        "second_generation_merged_by_content": merged_duplicate is False,
        "legacy_fact_rows": len(legacy.facts),
        "two_generations_merged": merged_duplicate is False and len(legacy.facts) == 1,
        "gap_event_reread_after_reopen": len(reread),
        "gap_lost_after_reopen": gap_lost,
        "correct_design": {
            "identity": "(lineage_id, generation_id, stream-independent origin key)",
            "checkpoint": (
                "last event committed atomically with its facts; "
                "empty-batch heads are diagnostics only"
            ),
        },
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def render_report(report: NarrativeReport) -> str:
    lines: list[str] = []
    lines.append("=" * 72)
    lines.append("Fact table rename / dual-listener scenario")
    lines.append("=" * 72)
    lines.append(f"source business events        : {report.source_business_events}")
    lines.append(f"confirmed facts (distinct)    : {report.fact_count}")
    lines.append(f"delivery receipts (2x paths)  : {report.total_delivery_rows}")
    lines.append(f"facts with 2 deliveries       : {report.facts_with_two_deliveries}")
    lines.append(
        f"lineages / generations        : {report.lineage_count} / {len(report.generation_births)}"
    )
    lines.append(f"generation births              : {', '.join(report.generation_births)}")
    lines.append(f"watcher states                 : {report.watcher_states}")
    lines.append(f"invalid credential ranges      : {report.invalid_credential_ranges}")
    lines.append(f"identical twins distinct facts : {report.twins_have_distinct_facts}")
    lines.append(f"same origin confirmed once     : {report.same_origin_confirmed_once}")
    lines.append(f"durable reopen fact count      : {report.durable_reopen_count}")
    if report.recovery is not None:
        rec = report.recovery
        lines.append("- recovery --------------------")
        lines.append(
            f"  total / committed before exit: {rec.total_events} / {rec.confirmed_before_crash}"
        )
        lines.append(
            f"  re-read events               : {rec.reread_events} "
            f"({rec.reread_ratio:.2%} of full replay)"
        )
        lines.append(f"  gap recovered                : {rec.gap_recovered} ({rec.gap_origin_id})")
        lines.append(f"  all origins confirmed        : {rec.all_origins_confirmed}")
    if report.performance is not None:
        perf = report.performance
        lines.append("- performance -----------------")
        lines.append(
            f"  engine {perf['event_count']} events batches : {perf['engine_seconds']}s "
            f"({perf['engine_rate_per_second']} events/s, facts={perf['engine_fact_count']})"
        )
        lines.append(
            f"  fast path while slow gated   : {perf['fast_path_seconds']}s "
            f"(fast={perf['fast_fact_count']}, slow={perf['slow_fact_count']}, "
            f"drained={perf['runner_drained']})"
        )
    lines.append("- checks ----------------------")
    for name, passed in report.checks.items():
        lines.append(f"  [{'PASS' if passed else 'FAIL'}] {name}")
    legacy = legacy_failure_demo()
    lines.append("- legacy contrast -------------")
    lines.append(f"  {json.dumps(legacy, ensure_ascii=False)}")
    lines.append("=" * 72)
    lines.append("RESULT: ALL CHECKS PASSED" if report.ok else "RESULT: FAILURES PRESENT")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Run the rename-aware fact-table scenario.")
    parser.add_argument("--state-dir", default=None, help="directory for durable SQLite state")
    parser.add_argument("--quick", action="store_true", help="use small event counts (smoke run)")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    parser.add_argument("--no-performance", action="store_true")
    parser.add_argument("--no-recovery", action="store_true")
    args = parser.parse_args(argv)

    if args.quick:
        report = run_narrative(
            args.state_dir,
            old_count=3000,
            continuation_count=1500,
            new_count=1500,
            run_recovery=not args.no_recovery,
            run_performance=not args.no_performance,
            recovery_total=6000,
            recovery_confirmed=5700,
        )
    else:
        report = run_narrative(
            args.state_dir,
            run_recovery=not args.no_recovery,
            run_performance=not args.no_performance,
        )

    if args.json:
        payload = {
            "report": asdict(report),
            "legacy": legacy_failure_demo(),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    else:
        print(render_report(report))
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
