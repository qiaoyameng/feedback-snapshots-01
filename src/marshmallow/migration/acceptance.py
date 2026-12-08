"""Executable acceptance narrative for the compatibility migration.

:func:`run_acceptance` drives the exact incidents and acceptance criteria from
the task brief against the real schemas, ledger, gateway, rollback path and
streaming migration runner.  It returns a structured :class:`AcceptanceReport`
whose ``checks`` can be asserted by the test suite and printed by
``examples/migration_acceptance.py``.

The scenario covers:

1. old grams vs new amount+unit equivalence under unit conversion;
2. display-unit changes never changing canonical grams (inventory shrink fix);
3. equivalent dual writes collapsing to one entity with two sources;
4. interleaved v1/v2 resubmission and request-id retries;
5. genuine conflicts naming both sources plus explicit resolution;
6. explicit revocation empties the quantity and survives omitted-field rollback;
7. absent quantity sub-object/field is a no-op;
8. history and same-named quantities on another device stay isolated;
9. close/reopen with only one side ever written;
10. rollback export + replay into a fresh old system, clears preserved;
11. streaming backfill with injected retry failures;
12. the 64 MiB retry peak and <=20% old-request p95 overhead budgets.
"""

from __future__ import annotations

import itertools
import tempfile
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from .backfill import (
    BackfillRunner,
    LedgerBackfillSink,
    OldRecord,
    SqliteOldSource,
)
from .gateway import CompatibilityGateway, MigrationCohort, ReconciliationReport
from .ledger import ReconciliationLedger
from .model import EntityId, Source
from .perf import (
    LatencyReport,
    MemoryReport,
    format_bytes,
    measure_old_request_overhead,
    measure_retry_memory,
)
from .quantity import RETRY_EXTRA_PEAK_LIMIT_BYTES, Unit

WAREHOUSE = "wh-main"
DEVICE_A = "scale-A"
DEVICE_B = "scale-B"
RICE = "rice"
FLOUR = "flour"
SUGAR = "sugar"
SALT = "salt"
OIL = "oil"
HONEY = "honey"


@dataclass
class Check:
    name: str
    passed: bool
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "passed": self.passed, "detail": self.detail}


@dataclass
class AcceptanceReport:
    workdir: Path
    checks: list[Check] = field(default_factory=list)
    responses: list[dict[str, Any]] = field(default_factory=list)
    old_report: list[dict[str, Any]] = field(default_factory=list)
    new_ledger: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    rollback_payloads: list[dict[str, Any]] = field(default_factory=list)
    rollback_target_report: list[dict[str, Any]] = field(default_factory=list)
    reconcile_main: dict[str, Any] | None = None
    reconcile_rollback: dict[str, Any] | None = None
    backfill_report: dict[str, Any] | None = None
    latency: LatencyReport | None = None
    memory: MemoryReport | None = None

    @property
    def ok(self) -> bool:
        return bool(self.checks) and all(check.passed for check in self.checks)

    def failed_checks(self) -> list[Check]:
        return [check for check in self.checks if not check.passed]


class Clock:
    """Deterministic UTC-ish clock for the narrative."""

    def __init__(self) -> None:
        self._counter = itertools.count(0)

    def __call__(self) -> str:
        second = next(self._counter)
        return f"2026-12-09T08:{second // 60:02d}:{second % 60:02d}+00:00"


def _v1(
    request_id: str,
    item: str,
    grams: Any,
    *,
    device: str = DEVICE_A,
    warehouse: str = WAREHOUSE,
    **extra: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "request_id": request_id,
        "warehouse_id": warehouse,
        "device_id": device,
        "item_id": item,
        "metric": "weight",
        "grams": grams,
    }
    payload.update(extra)
    return payload


def _v2(
    request_id: str,
    item: str,
    amount: Any,
    unit: str,
    *,
    device: str = DEVICE_A,
    warehouse: str = WAREHOUSE,
    **extra: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "request_id": request_id,
        "warehouse_id": warehouse,
        "device_id": device,
        "item_id": item,
        "metric": "weight",
        "quantity": {"amount": amount, "unit": unit},
    }
    payload.update(extra)
    return payload


def _entity_row(
    rows: list[dict[str, Any]],
    device: str,
    item: str,
    *,
    warehouse: str = WAREHOUSE,
    metric: str = "weight",
) -> dict[str, Any]:
    for row in rows:
        if (
            row["warehouse_id"] == warehouse
            and row["device_id"] == device
            and row["item_id"] == item
            and row.get("metric", "weight") == metric
        ):
            return row
    raise KeyError(f"row not found: {warehouse}/{device}/{item}/{metric}")


def _grams(row: dict[str, Any]) -> Decimal | None:
    return None if row.get("grams") is None else Decimal(str(row["grams"]))


def run_acceptance(
    workdir: str | Path | None = None,
    *,
    latency_iterations: int = 6_000,
    latency_warmup: int = 800,
    memory_records: int = 40_000,
    run_performance: bool = True,
) -> AcceptanceReport:
    workdir_path = (
        Path(workdir)
        if workdir is not None
        else Path(tempfile.mkdtemp(prefix="migration-acceptance-"))
    )
    workdir_path.mkdir(parents=True, exist_ok=True)
    report = AcceptanceReport(workdir=workdir_path)
    clock = Clock()

    def check(name: str, condition: bool, detail: str = "") -> None:
        report.checks.append(Check(name=name, passed=bool(condition), detail=detail))

    # ------------------------------------------------------------ phase 1: dual run
    journal = workdir_path / "journal.jsonl"
    ledger = ReconciliationLedger(journal, clock=clock)
    gw = CompatibilityGateway(
        ledger,
        cohort=MigrationCohort.all(),
        display_unit=Unit.KILOGRAM,
        clock=clock,
    )

    responses: list[dict[str, Any]] = []

    def send(payload: dict[str, Any], version: str = "auto") -> dict[str, Any]:
        if version == "v1":
            result = gw.handle_v1(payload)
        elif version == "v2":
            result = gw.handle_v2(payload)
        else:
            result = gw.handle(payload)
        responses.append(result)
        return result

    # Rice on scale-A: the same physical 1250 g expressed several ways and
    # submitted interleaved across both generations.
    send(_v1("r-v1-rice-1", RICE, 1250))
    send(_v2("r-v2-rice-kg", RICE, "1.25", "kg"))
    duplicate = send(_v1("r-v1-rice-1", RICE, 1250))  # exact retry, same request id
    send(_v2("r-v2-rice-mg", RICE, "1250000", "mg"))
    send(_v1("r-v1-rice-str", RICE, "1250"))
    send(_v2("r-v2-rice-lb", RICE, "2.7557784769", "lb"))  # ~1250 g, within tolerance

    rice_state = ledger.get_state(EntityId(WAREHOUSE, DEVICE_A, RICE))
    check(
        "equivalent dual writes collapse to one entity",
        rice_state is not None
        and rice_state.status.value == "valued"
        and rice_state.canonical_grams == Decimal(1250),
        f"canonical={rice_state.canonical_grams if rice_state else None}",
    )
    check(
        "both sources retained as provenance on the single entry",
        rice_state is not None
        and set(rice_state.claims) == {Source.V1, Source.V2}
        and rice_state.claims[Source.V1].claim_count == 2
        and rice_state.claims[Source.V2].claim_count == 3,
        f"claims={ {s.value: c.claim_count for s, c in rice_state.claims.items()} if rice_state else None }",
    )
    check(
        "duplicate request_id retry is applied once",
        duplicate["outcome"] == "duplicate" and duplicate["duplicate"] is True,
        f"outcome={duplicate['outcome']}",
    )

    # The display-unit incident: rendering in other units never moves grams.
    old_report_1 = gw.old_report(WAREHOUSE)
    rice_old_row = _entity_row(old_report_1, DEVICE_A, RICE)
    view_g = _entity_row(gw.new_ledger(WAREHOUSE, unit="g"), DEVICE_A, RICE)
    view_kg = _entity_row(gw.new_ledger(WAREHOUSE, unit="kg"), DEVICE_A, RICE)
    view_mg = _entity_row(gw.new_ledger(WAREHOUSE, unit="mg"), DEVICE_A, RICE)
    view_lb = _entity_row(gw.new_ledger(WAREHOUSE, unit="lb"), DEVICE_A, RICE)
    check(
        "old report reads canonical grams regardless of display unit",
        _grams(rice_old_row) == Decimal(1250),
        f"old grams={rice_old_row['grams']}",
    )
    check(
        "new quantity renders correctly in g/kg/mg/lb",
        Decimal(view_g["quantity"]["amount"]) == Decimal(1250)
        and Decimal(view_kg["quantity"]["amount"]) == Decimal("1.25")
        and Decimal(view_mg["quantity"]["amount"]) == Decimal(1250000)
        and abs(Decimal(view_lb["quantity"]["amount"]) - Decimal("2.7557784769"))
        < Decimal("0.0001"),
        f"g={view_g['quantity']} kg={view_kg['quantity']} mg={view_mg['quantity']} "
        f"lb={view_lb['quantity']['amount']}",
    )
    rice_old_row_2 = _entity_row(gw.old_report(WAREHOUSE), DEVICE_A, RICE)
    check(
        "switching display unit repeatedly does not shrink old readback",
        _grams(rice_old_row_2) == Decimal(1250),
        f"after re-render old grams={rice_old_row_2['grams']}",
    )

    # Flour: written then explicitly cleared from the old side (flat null + flag).
    send(_v1("r-v1-flour-1", FLOUR, 500))
    flour_clear = send(
        _v1("r-v1-flour-clear", FLOUR, None, revoke=True, action="revoke")
    )
    flour_state = ledger.get_state(EntityId(WAREHOUSE, DEVICE_A, FLOUR))
    check(
        "explicit revocation empties the canonical quantity",
        flour_clear["outcome"] == "revoked"
        and flour_state is not None
        and flour_state.status.value == "cleared"
        and flour_state.canonical_grams is None,
        f"outcome={flour_clear['outcome']} status={flour_state.status.value if flour_state else None}",
    )

    # Honey: same clear expressed from the new side as an explicit quantity:null.
    send(_v2("r-v2-honey", HONEY, "300", "g"))
    honey_null_clear = send(
        {
            "request_id": "r-v2-honey-null",
            "warehouse_id": WAREHOUSE,
            "device_id": DEVICE_A,
            "item_id": HONEY,
            "metric": "weight",
            "quantity": None,
        },
        version="v2",
    )
    honey_state = ledger.get_state(EntityId(WAREHOUSE, DEVICE_A, HONEY))
    check(
        "explicit new-side quantity:null is also a revocation",
        honey_null_clear["outcome"] == "revoked"
        and honey_state is not None
        and honey_state.status.value == "cleared",
        f"outcome={honey_null_clear['outcome']}",
    )

    # Sugar: old-only write; then an absent v2 sub-object and an absent v1 field.
    send(_v1("r-v1-sugar", SUGAR, 750))
    sugar_no_quantity = {
        "request_id": "r-v2-sugar-absent",
        "warehouse_id": WAREHOUSE,
        "device_id": DEVICE_A,
        "item_id": SUGAR,
        "metric": "weight",
        "note": "rollback-ish envelope without the quantity sub-object",
    }
    sugar_absent = send(sugar_no_quantity, version="v2")
    sugar_no_grams = send(
        {
            "request_id": "r-v1-sugar-nograms",
            "warehouse_id": WAREHOUSE,
            "device_id": DEVICE_A,
            "item_id": SUGAR,
            "metric": "weight",
        },
        version="v1",
    )
    sugar_state = ledger.get_state(EntityId(WAREHOUSE, DEVICE_A, SUGAR))
    check(
        "absent new sub-object is a no-op and keeps the old value",
        sugar_absent["outcome"] == "preserved"
        and sugar_state is not None
        and sugar_state.canonical_grams == Decimal(750),
        f"outcome={sugar_absent['outcome']} grams={sugar_state.canonical_grams if sugar_state else None}",
    )
    check(
        "absent old grams field is a no-op and keeps the value",
        sugar_no_grams["outcome"] == "preserved",
        f"outcome={sugar_no_grams['outcome']}",
    )

    # Salt: new-only write.
    send(_v2("r-v2-salt", SALT, "0.5", "kg"))

    # Device B has the same-named rice quantity but a different physical value.
    send(_v1("r-v1-rice-devB", RICE, 2000, device=DEVICE_B))
    rice_b = ledger.get_state(EntityId(WAREHOUSE, DEVICE_B, RICE))
    rice_a = ledger.get_state(EntityId(WAREHOUSE, DEVICE_A, RICE))
    check(
        "same-named quantity on another device stays isolated",
        rice_b is not None
        and rice_b.canonical_grams == Decimal(2000)
        and rice_a is not None
        and rice_a.canonical_grams == Decimal(1250),
        f"A={rice_a.canonical_grams if rice_a else None} B={rice_b.canonical_grams if rice_b else None}",
    )

    # Oil: a real disagreement between sources -> conflict naming both.
    send(_v1("r-v1-oil", OIL, 1000))
    oil_conflict_resp = send(_v2("r-v2-oil-conflict", OIL, "2", "kg"))
    conflict = oil_conflict_resp["conflict"]
    conflict_sources = (
        {entry["source"] for entry in conflict["entries"]} if conflict else set()
    )
    conflict_grams = (
        {Decimal(entry["grams"]) for entry in conflict["entries"]}
        if conflict
        else set()
    )
    check(
        "genuine disagreement raises a conflict naming both sources and grams",
        oil_conflict_resp["outcome"] == "conflict"
        and conflict is not None
        and conflict_sources == {"v1", "v2"}
        and conflict_grams == {Decimal(1000), Decimal(2000)}
        and all(entry.get("payload") for entry in conflict["entries"]),
        f"sources={conflict_sources} grams={conflict_grams}",
    )
    oil_state = ledger.get_state(EntityId(WAREHOUSE, DEVICE_A, OIL))
    check(
        "conflict does not silently overwrite canonical value",
        oil_state is not None and oil_state.canonical_grams == Decimal(1000),
        f"canonical={oil_state.canonical_grams if oil_state else None}",
    )
    resolved = gw.ledger.resolve_conflict(
        conflict["id"], request_id="resolve-oil-v2", choice=Source.V2
    )
    resolved_oil = ledger.get_state(EntityId(WAREHOUSE, DEVICE_A, OIL))
    check(
        "explicit conflict resolution picks the new source value",
        resolved.outcome.value == "resolved"
        and resolved_oil is not None
        and resolved_oil.canonical_grams == Decimal(2000),
        f"resolved={resolved.outcome.value}",
    )

    # History isolation: per-entity append-only trails never cross entities.
    rice_history = gw.history(EntityId(WAREHOUSE, DEVICE_A, RICE))
    sugar_history = gw.history(EntityId(WAREHOUSE, DEVICE_A, SUGAR))
    flour_history = gw.history(EntityId(WAREHOUSE, DEVICE_A, FLOUR))
    check(
        "history is scoped per entity and never shares events",
        all(
            event["item_id"] == RICE and event["device_id"] == DEVICE_A
            for event in rice_history
        )
        and all(event["item_id"] == SUGAR for event in sugar_history)
        and any(event["kind"] == "revoke" for event in flour_history)
        and not any(
            event["item_id"] in {SUGAR, FLOUR, OIL, HONEY} for event in rice_history
        ),
        f"rice_events={len(rice_history)} sugar_events={len(sugar_history)} flour_events={len(flour_history)}",
    )

    report.responses = responses
    report.conflicts = gw.conflicts(warehouse_id=WAREHOUSE)
    report.old_report = gw.old_report(WAREHOUSE)
    report.new_ledger = gw.new_ledger(WAREHOUSE)

    # ------------------------------------------------------------ phase 2: reopen
    ledger.close()
    ledger2 = ReconciliationLedger(journal, clock=clock)
    gw2 = CompatibilityGateway(
        ledger2,
        cohort=MigrationCohort.all(),
        display_unit=Unit.KILOGRAM,
        clock=clock,
    )

    reopened_reconcile = gw2.reconcile(WAREHOUSE)
    report.reconcile_main = _reconcile_dict(reopened_reconcile)
    # Entities: scale-A rice/flour/honey/sugar/salt/oil (6) + scale-B rice (1) = 7.
    check(
        "reopen replays journal and old report matches new ledger for every entity",
        reopened_reconcile.consistent and len(reopened_reconcile.matched) == 7,
        f"matched={len(reopened_reconcile.matched)} mismatches={len(reopened_reconcile.mismatches)} "
        f"missing_old={len(reopened_reconcile.missing_in_old)} missing_new={len(reopened_reconcile.missing_in_new)}",
    )

    reopened_old = gw2.old_report(WAREHOUSE)
    reopened_new = gw2.new_ledger(WAREHOUSE)
    sugar_old = _entity_row(reopened_old, DEVICE_A, SUGAR)
    sugar_new = _entity_row(reopened_new, DEVICE_A, SUGAR)
    check(
        "old-only write (sugar) is readable from the new ledger after reopen",
        _grams(sugar_old) == Decimal(750)
        and Decimal(str(sugar_new["canonical_grams"])) == Decimal(750)
        and sugar_new["quantity"]["amount"] == "0.75",
        f"old={sugar_old['grams']} new={sugar_new['quantity']}",
    )
    salt_old = _entity_row(reopened_old, DEVICE_A, SALT)
    salt_new = _entity_row(reopened_new, DEVICE_A, SALT)
    check(
        "new-only write (salt) is readable in the old report after reopen",
        _grams(salt_old) == Decimal(500)
        and salt_new["quantity"] == {"amount": "0.5", "unit": "kg"},
        f"old={salt_old['grams']}",
    )
    flour_old = _entity_row(reopened_old, DEVICE_A, FLOUR)
    flour_new = _entity_row(reopened_new, DEVICE_A, FLOUR)
    honey_old = _entity_row(reopened_old, DEVICE_A, HONEY)
    honey_new = _entity_row(reopened_new, DEVICE_A, HONEY)
    check(
        "cleared records survive reopen as empty on both views",
        flour_old["status"] == "cleared"
        and flour_old["grams"] is None
        and flour_new["status"] == "cleared"
        and flour_new["quantity"] is None
        and honey_old["status"] == "cleared"
        and honey_new["quantity"] is None,
        f"flour_old={flour_old} honey_new={honey_new}",
    )
    check(
        "device-B rice remains a distinct row after reopen",
        _grams(_entity_row(reopened_old, DEVICE_B, RICE)) == Decimal(2000)
        and _grams(_entity_row(reopened_old, DEVICE_A, RICE)) == Decimal(1250),
        "device isolation persisted",
    )

    # ------------------------------------------------------------ phase 3: rollback
    rollback_payloads = gw2.rollback_v1_requests(WAREHOUSE)
    report.rollback_payloads = rollback_payloads
    flour_rollback = next(
        (
            payload
            for payload in rollback_payloads
            if payload["item_id"] == FLOUR and payload["device_id"] == DEVICE_A
        ),
        None,
    )
    check(
        "rollback exports an explicit clear for the emptied record (field never omitted)",
        flour_rollback is not None
        and "grams" in flour_rollback
        and flour_rollback["grams"] is None
        and flour_rollback["revoke"] is True,
        f"payload={flour_rollback}",
    )
    check(
        "every rollback payload carries its quantity field explicitly",
        all("grams" in payload for payload in rollback_payloads),
        f"payloads={len(rollback_payloads)}",
    )

    rollback_journal = workdir_path / "rollback-journal.jsonl"
    target_ledger = ReconciliationLedger(rollback_journal, clock=clock)
    target = CompatibilityGateway(
        target_ledger, cohort=MigrationCohort.all(), clock=clock
    )
    replay_results = gw2.replay_rollback(target, WAREHOUSE)
    # Interleaved resubmission of the whole rollback batch (retries).
    replay_results_again = gw2.replay_rollback(target, WAREHOUSE)
    report.rollback_target_report = target.old_report(WAREHOUSE)
    rollback_reconcile = target.reconcile(WAREHOUSE)
    report.reconcile_rollback = _reconcile_dict(rollback_reconcile)
    check(
        "rollback replay reconstructs old report and new ledger identically",
        rollback_reconcile.consistent
        and _row_signature(target.old_report(WAREHOUSE))
        == _row_signature(gw2.old_report(WAREHOUSE)),
        f"reconcile={report.reconcile_rollback}",
    )
    target_flour = _entity_row(target.old_report(WAREHOUSE), DEVICE_A, FLOUR)
    check(
        "regression: cleared warehouse record is not backfilled by old value on rollback",
        target_flour["status"] == "cleared" and target_flour["grams"] is None,
        f"target flour row={target_flour}",
    )
    check(
        "rollback batch retries are idempotent",
        all(result["outcome"] == "duplicate" for result in replay_results_again)
        and len(replay_results) == len(rollback_payloads),
        f"first={[r['outcome'] for r in replay_results]} "
        f"second={[r['outcome'] for r in replay_results_again]}",
    )

    # The exact incident-2 shape: an omitted-field rollback envelope for a
    # cleared entity must be a no-op against the restored old system.
    buggy_omit = {
        "request_id": "buggy-omit-flour-on-rollback",
        "warehouse_id": WAREHOUSE,
        "device_id": DEVICE_A,
        "item_id": FLOUR,
        "metric": "weight",
    }
    omit_result = target.handle_v1(buggy_omit)
    target_flour_after_omit = _entity_row(target.old_report(WAREHOUSE), DEVICE_A, FLOUR)
    check(
        "omitted quantity in a rollback envelope cannot resurrect a clear",
        omit_result["outcome"] == "preserved"
        and target_flour_after_omit["status"] == "cleared"
        and target_flour_after_omit["grams"] is None,
        f"outcome={omit_result['outcome']} row={target_flour_after_omit}",
    )

    ledger2.close()
    target_ledger.close()

    # ------------------------------------------------------------ phase 4: backfill
    bf_dir = workdir_path / "backfill"
    bf_dir.mkdir(exist_ok=True)
    records = [
        OldRecord(
            id=index + 1,
            warehouse_id=WAREHOUSE,
            device_id=DEVICE_A if index % 2 == 0 else DEVICE_B,
            item_id=f"bulk-item-{index % 40}",
            grams=Decimal(1000 + (index % 9000)),
        )
        for index in range(2_400)
    ]
    source = SqliteOldSource.create_and_populate(bf_dir / "old.sqlite", records)
    bf_ledger = ReconciliationLedger(bf_dir / "new-journal.jsonl")
    sink = LedgerBackfillSink(bf_ledger)

    def fail_every_seventh(batch: Any, attempt: int) -> bool:
        return attempt == 1 and batch.cursor.batch_no % 7 == 0

    runner = BackfillRunner(
        source, sink, batch_size=128, max_attempts=4, failure_policy=fail_every_seventh
    )
    bf_run = runner.run()
    source.close()
    bf_gw = CompatibilityGateway(bf_ledger, cohort=MigrationCohort.all())
    bf_reconcile = bf_gw.reconcile(WAREHOUSE)
    report.backfill_report = {
        "total": bf_run.total_records,
        "applied": bf_run.applied_records,
        "batches": bf_run.batches_seen,
        "retried_batches": bf_run.retried_batches,
        "retry_attempts": bf_run.retry_attempts,
        "max_retry_queue": bf_run.max_retry_queue,
        "succeeded": bf_run.succeeded,
        "reconcile_consistent": bf_reconcile.consistent,
        "matched_entities": len(bf_reconcile.matched),
    }
    check(
        "streaming backfill migrates every row with cursor retries and reconciles",
        bf_run.succeeded
        and bf_run.retried_batches > 0
        and bf_reconcile.consistent
        and bf_run.applied_records == len(records),
        str(report.backfill_report),
    )
    bf_ledger.close()

    # ------------------------------------------------------------ phase 5: NFRs
    if run_performance:
        latency = measure_old_request_overhead(
            iterations=latency_iterations, warmup=latency_warmup
        )
        report.latency = latency
        check(
            "normal non-migrating old-request p95 overhead <= 20%",
            latency.within_budget,
            f"baseline_p95={latency.baseline_p95_ns / 1000:.2f} us "
            f"gateway_p95={latency.gateway_p95_ns / 1000:.2f} us ratio={latency.p95_ratio:.3f} "
            f"(limit 1.20)",
        )
        memory = measure_retry_memory(
            record_count=memory_records,
            batch_size=128,
            fail_every=3,
            sqlite_path=workdir_path / "retry-memory.sqlite",
        )
        report.memory = memory
        check(
            "migration lagging-retry extra peak <= 64 MiB",
            memory.within_budget,
            f"traced_peak={format_bytes(memory.traced_peak_bytes)} "
            f"rss_peak={format_bytes(memory.rss_peak_bytes)} "
            f"retried_batches={memory.retried_batches} max_queue={memory.max_retry_queue} "
            f"limit={format_bytes(RETRY_EXTRA_PEAK_LIMIT_BYTES)}",
        )

    return report


def _reconcile_dict(report: ReconciliationReport) -> dict[str, Any]:
    return {
        "consistent": report.consistent,
        "matched": len(report.matched),
        "mismatches": report.mismatches,
        "missing_in_old": report.missing_in_old,
        "missing_in_new": report.missing_in_new,
    }


def _row_signature(rows: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    return sorted(
        (
            row["warehouse_id"],
            row["device_id"],
            row["item_id"],
            row.get("metric", "weight"),
            row["status"],
            str(row["grams"]) if row.get("grams") is not None else None,
        )
        for row in rows
    )
