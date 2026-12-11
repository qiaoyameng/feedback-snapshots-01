"""Local regression entry library for the two settlement report exits.

``run_regression`` drives a real SQLite database through the installed
``databases`` async stack and verifies, among other things:

* the old scalar exit keeps returning raw ``None`` / ``0``;
* A records an explicit zero, B keeps a NULL-amount detail as unknown, and
  C keeps zero detail rows apart from its count-0 aggregate row;
* the shared alias ``amount`` never crosses between the scalar and
  multi-column exits under concurrent emission;
* a paged official report stays on one snapshot while another connection
  commits amount 7 between pages; the next report sees it;
* the 100,000-row segmented batch folds NULLs out of totals but keeps them as
  received details, distinguishes the single-row legal-zero window, resumes
  from a checkpoint so outage data only touches the pending window tail,
  enforces claim identity, and keeps parallel receipts separate;
* three negative-control mutants (duplicate re-claim, empty aggregate treated
  as a signed detail, cross-version page stitching) are each caught.

The CLI in ``scripts/run_settlement_regression.py`` is a thin wrapper around
``main`` in this module.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import pathlib
import tempfile
import tracemalloc
from typing import Any, Optional

from databases import Database

from .batch import (
    BatchInterrupted,
    DuplicateClaimError,
    claim_batch,
    count_claims,
    latest_source_probe_status,
    read_signoff,
    run_batch_settlement,
)
from .fixtures import World, create_world
from .mutants import (
    BuggyClaimLedger,
    mutant_cross_version_pages,
    mutant_empty_aggregate_as_detail,
    mutant_shared_alias_scalar_value,
)
from .new_exit import (
    AGGREGATE_SQL,
    NewStructuredExit,
    build_dual_exit_bundle,
    build_snapshot_paged_report,
)
from .old_exit import OldScalarExit, render_legacy_scalar
from .pagination import FragmentTelemetry
from .receipt import ReceiptRegistry, ReceiptStore, StatusReceipt
from .schema import (
    BATCH_ID,
    GROUP_ALIAS_MULTI,
    GROUP_ALIAS_SCALAR,
    GROUP_A,
    GROUP_B,
    GROUP_C,
    GROUP_EMPTY,
    GROUP_PAGES,
    LEGACY_BATCH_ID,
    LEGACY_WINDOW_ID,
)


class CheckFailure(AssertionError):
    """Raised when an acceptance invariant is violated."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise CheckFailure(message)


@dataclasses.dataclass
class CheckResult:
    check_id: str
    title: str
    exits: list[str]
    passed: bool
    evidence: dict[str, Any] = dataclasses.field(default_factory=dict)
    error: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass
class RunContext:
    world: World
    store: ReceiptStore
    registry: ReceiptRegistry


@dataclasses.dataclass
class RegressionOutcome:
    workdir: pathlib.Path
    results: list[CheckResult]
    artifact_files: dict[str, str] = dataclasses.field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return all(result.passed for result in self.results)

    def to_dict(self) -> dict[str, Any]:
        return {
            "workdir": str(self.workdir),
            "passed": self.passed,
            "total_checks": len(self.results),
            "passed_checks": sum(1 for result in self.results if result.passed),
            "artifact_files": self.artifact_files,
            "results": [result.to_dict() for result in self.results],
        }

    def write_json(self, path: pathlib.Path) -> pathlib.Path:
        path = pathlib.Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return path


# ---------------------------------------------------------------------------
# Shared validators (used by positive checks and mutation probes alike)
# ---------------------------------------------------------------------------


def validate_scalar_zero_cell(amount_raw: Any, amount_cell: str) -> None:
    require(amount_raw == 0 and amount_raw is not None,
            f"scalar zero must stay raw 0, got {amount_raw!r}")
    require(amount_cell == "0",
            f"legacy zero cell must render '0', got {amount_cell!r}")


def validate_a_group(group: dict[str, Any]) -> None:
    require(group["status"] == "settled_zero", f"A status={group['status']!r}")
    require(group["amount_total"] == 0, f"A total={group['amount_total']!r}")
    require(group["amount_known"] is True, "A zero must be amount_known")
    require(group["total_state"] == "explicit_zero", f"A total_state={group['total_state']!r}")
    require(group["received_detail_count"] == 1, "A must have one received detail")
    require(group["detail_query_returned_rows"] == 1, "A detail channel must return one row")
    require(group["aggregate_row_returned"] is True, "A aggregate row must be present")
    details = group["details"]
    require(len(details) == 1, "A must keep exactly one detail")
    require(details[0]["amount"] == 0, "A detail amount must be 0")
    require(details[0]["amount_state"] == "zero", "A detail state must be 'zero'")


def validate_b_group(group: dict[str, Any]) -> None:
    require(group["status"] == "amount_unknown", f"B status={group['status']!r}")
    require(group["amount_total"] is None, "B SUM over the NULL row must be None")
    require(group["amount_known"] is False, "B amount must be unknown")
    require(group["total_state"] == "unknown", f"B total_state={group['total_state']!r}")
    require(group["received_detail_count"] == 1, "B NULL row still counts as received")
    require(group["detail_query_returned_rows"] == 1, "B detail channel returns one row")
    require(group["aggregate"]["detail_count"] == 1, "B aggregate count must be 1")
    require(group["aggregate"]["non_null_amount_count"] == 0, "B non-null count must be 0")
    details = group["details"]
    require(len(details) == 1, "B must preserve one detail")
    require(details[0]["amount"] is None, "B detail amount must stay NULL")
    require(details[0]["amount_state"] == "unknown", "B detail state must be 'unknown'")


def validate_c_group(group: dict[str, Any]) -> None:
    require(group["status"] == "empty", f"C status={group['status']!r}")
    require(group["detail_query_returned_rows"] == 0, "C detail request must return zero rows")
    require(group["details"] == [], "C must not fabricate details from the aggregate")
    require(group["aggregate_row_returned"] is True, "C aggregate request must return its row")
    require(group["aggregate"]["row_returned"] is True, "C aggregate snapshot row flag")
    require(group["aggregate"]["detail_count"] == 0, "C aggregate actual count must be 0")
    require(group["aggregate"]["non_null_amount_count"] == 0, "C aggregate non-null count 0")
    require(group["received_detail_count"] == 0, "C received count must be 0")
    require(group["count_channel_consistent"] is True, "C channels must agree on zero")


def validate_alias_bundle(bundle: dict[str, Any]) -> None:
    scalar = bundle["scalar"]
    structured = bundle["structured"]
    validate_scalar_zero_cell(scalar["amount_raw"], scalar["amount_cell"])
    require(scalar["group_id"] == GROUP_ALIAS_SCALAR, "scalar group identity")
    amounts = [item["amount"] for item in structured["details"]]
    require(amounts == [None, 5], f"DM alias amounts must be [None, 5], got {amounts!r}")
    states = [item["amount_state"] for item in structured["details"]]
    require(states == ["unknown", "known"], f"DM states={states!r}")
    require(structured["amount_total"] == 5, "DM total must be 5 (NULL ignored)")
    require(structured["group_id"] == GROUP_ALIAS_MULTI, "structured group identity")


def validate_page_report(
    receipt: StatusReceipt, expected_amounts: list[int], group_id: str = GROUP_PAGES
) -> None:
    group = receipt.groups[group_id]
    amounts = [item["amount"] for item in group["details"]]
    require(amounts == expected_amounts,
            f"page report {group_id} amounts {amounts!r} != expected {expected_amounts!r}")
    require(len(receipt.pages) >= 2, "paged report must record at least two pages")
    require(all(page["row_count"] <= 2 for page in receipt.pages), "page size contract")


def validate_single_claim_rows(rows: list[dict[str, str]], claim_key: str) -> None:
    key_rows = [row for row in rows if row["claim_key"] == claim_key]
    require(len(key_rows) == 1, f"claim {claim_key} must have exactly one ledger row, got {len(key_rows)}")


def validate_receipt_isolation(receipt_a: StatusReceipt, receipt_b: StatusReceipt) -> None:
    require(receipt_a.receipt_id != receipt_b.receipt_id, "parallel receipts need distinct ids")
    require(receipt_a.export_id != receipt_b.export_id, "parallel exports need distinct export ids")
    require(receipt_a.groups == receipt_b.groups, "parallel numeric values must be identical")


# ---------------------------------------------------------------------------
# Individual acceptance checks
# ---------------------------------------------------------------------------


async def check_scalar_contract(ctx: RunContext) -> dict[str, Any]:
    evidence: dict[str, Any] = {}
    async with Database(ctx.world.url, timeout=30) as database:
        raw = {
            "A_amount_zero": await database.fetch_val(
                "SELECT amount AS amount FROM details WHERE group_id='A' ORDER BY id LIMIT 1",
                column="amount",
            ),
            "B_amount_null": await database.fetch_val(
                "SELECT amount AS amount FROM details WHERE group_id='B' ORDER BY id LIMIT 1",
                column="amount",
            ),
            "C_amount_no_row": await database.fetch_val(
                "SELECT amount AS amount FROM details WHERE group_id='C' ORDER BY id LIMIT 1",
                column="amount",
            ),
            "C_count_zero": await database.fetch_val(
                "SELECT COUNT(*) FROM details WHERE group_id='C'"
            ),
            "C_sum_empty_null": await database.fetch_val(
                "SELECT SUM(amount) FROM details WHERE group_id='C'"
            ),
            "PE_count_zero": await database.fetch_val(
                "SELECT COUNT(*) FROM details WHERE group_id='PE'"
            ),
            "PE_amount_no_row": await database.fetch_val(
                "SELECT amount FROM details WHERE group_id='PE' ORDER BY id LIMIT 1"
            ),
            "A_sum_explicit_zero": await database.fetch_val(
                "SELECT SUM(amount) FROM details WHERE group_id='A'"
            ),
        }
        evidence["raw_scalar_values"] = {key: repr(value) for key, value in raw.items()}
        require(raw["A_amount_zero"] == 0 and raw["A_amount_zero"] is not None,
                "old scalar port must return raw 0 for A")
        require(raw["B_amount_null"] is None, "old scalar port returns None for NULL amount")
        require(raw["C_amount_no_row"] is None, "old scalar port returns None for no rows")
        require(raw["C_sum_empty_null"] is None, "SUM over empty input is None")
        require(raw["C_count_zero"] == 0, "COUNT over empty input is scalar 0")
        require(raw["PE_count_zero"] == 0, "empty group count is scalar 0")
        require(raw["A_sum_explicit_zero"] == 0, "SUM of a zero row is explicit 0")
        require(render_legacy_scalar(0) == "0", "zero cell must not be blank")
        require(render_legacy_scalar(None) == "", "None cell stays the legacy blank")

        old_exit = OldScalarExit(database)
        old_reports = {}
        for group_id in [GROUP_A, GROUP_B, GROUP_C, GROUP_ALIAS_SCALAR,
                         GROUP_ALIAS_MULTI, GROUP_EMPTY, GROUP_PAGES]:
            report = await old_exit.build_group_report(group_id)
            old_reports[group_id] = report.to_dict()
        evidence["old_reports"] = old_reports
        require(old_reports[GROUP_ALIAS_SCALAR]["amount_raw"] == 0,
                "alias scalar group DA must keep zero")
        require(old_reports[GROUP_ALIAS_SCALAR]["amount_cell"] == "0",
                "alias scalar group DA zero cell preserved")
    return evidence


async def check_scenario_a(ctx: RunContext) -> dict[str, Any]:
    async with Database(ctx.world.url, timeout=30) as database:
        exit_new = NewStructuredExit(database, store=ctx.store)
        receipt = await exit_new.build_report([GROUP_A])
        reopened = ctx.store.load(receipt.receipt_id)
        validate_a_group(reopened.group(GROUP_A))
        require(reopened.to_dict() == StatusReceipt.load(ctx.store.path_for(receipt.receipt_id)).to_dict(),
                "receipt must round-trip through JSON")
        return {
            "receipt_id": receipt.receipt_id,
            "group": reopened.group(GROUP_A),
            "reopened_zero_detail": reopened.group(GROUP_A)["details"][0],
        }


async def check_scenario_b(ctx: RunContext) -> dict[str, Any]:
    async with Database(ctx.world.url, timeout=30) as database:
        exit_new = NewStructuredExit(database, store=ctx.store)
        receipt = await exit_new.build_report([GROUP_B])
        reopened = ctx.store.load(receipt.receipt_id)
        validate_b_group(reopened.group(GROUP_B))
        return {
            "receipt_id": receipt.receipt_id,
            "group": reopened.group(GROUP_B),
            "reopened_unknown_detail": reopened.group(GROUP_B)["details"][0],
        }


async def check_scenario_c(ctx: RunContext) -> dict[str, Any]:
    async with Database(ctx.world.url, timeout=30) as database:
        exit_new = NewStructuredExit(database, store=ctx.store)
        detail_rows = await exit_new.fetch_detail_records(GROUP_C)
        aggregate = await exit_new.fetch_aggregate_record(GROUP_C)
        require(detail_rows == [], "C detail channel must be empty")
        require(aggregate is not None, "C aggregate channel must return one row")
        require(int(aggregate["detail_count"]) == 0, "C aggregate count is 0")

        receipt = await exit_new.build_report([GROUP_C])
        reopened = ctx.store.load(receipt.receipt_id)
        group = reopened.group(GROUP_C)
        validate_c_group(group)
        return {
            "receipt_id": receipt.receipt_id,
            "detail_query_rows": len(detail_rows),
            "aggregate_query_rows": 1,
            "aggregate": {
                "detail_count": int(aggregate["detail_count"]),
                "non_null_amount_count": int(aggregate["non_null_amount_count"]),
                "amount_total": aggregate["amount_total"],
            },
            "group": group,
            "row_presence": {
                "detail_query_returned_rows": group["detail_query_returned_rows"],
                "aggregate_row_returned": group["aggregate_row_returned"],
                "aggregate_count": group["aggregate"]["detail_count"],
            },
        }


async def check_alias_dual_exit(ctx: RunContext) -> dict[str, Any]:
    async with Database(ctx.world.url, timeout=30) as database:
        bundle = await build_dual_exit_bundle(
            database, GROUP_ALIAS_SCALAR, GROUP_ALIAS_MULTI, store=ctx.store
        )
        validate_alias_bundle(bundle)

        exit_new = NewStructuredExit(database, store=ctx.store)
        receipt = await exit_new.build_report([GROUP_ALIAS_MULTI])
        ctx.registry.bind(receipt)
        return {"bundle": bundle, "structured_receipt_id": receipt.receipt_id}


async def check_cross_version_pages(ctx: RunContext) -> dict[str, Any]:
    reader = Database(ctx.world.url, timeout=30)
    writer = Database(ctx.world.url, timeout=30)
    evidence: dict[str, Any] = {}
    try:
        await reader.connect()
        await writer.connect()
        writer_state: dict[str, Any] = {}

        async def insert_amount_seven(_page_number: int) -> None:
            await writer.execute(
                "INSERT INTO details(group_id, window_id, amount, signed) "
                "VALUES ('PG', 'WPG', 7, 1)"
            )
            writer_state["pg_count_after_commit"] = await writer.fetch_val(
                "SELECT COUNT(*) FROM details WHERE group_id='PG'"
            )

        receipt_v1, telemetry_v1 = await build_snapshot_paged_report(
            reader, GROUP_PAGES, page_size=2, store=ctx.store,
            between_pages=insert_amount_seven,
        )
        validate_page_report(receipt_v1, [1, 2, 3])
        require(receipt_v1.snapshot["group_max_detail_id_at_first_read"] == 8,
                f"PG snapshot marker={receipt_v1.snapshot['group_max_detail_id_at_first_read']}")
        evidence["writer_state"] = writer_state
        evidence["v1"] = receipt_v1.to_dict()

        reopened_v1 = ctx.store.load(receipt_v1.receipt_id)
        validate_page_report(reopened_v1, [1, 2, 3])

        receipt_v2, _ = await build_snapshot_paged_report(
            reader, GROUP_PAGES, page_size=2, store=ctx.store
        )
        validate_page_report(receipt_v2, [1, 2, 3, 7])
        evidence["v2_receipt_id"] = receipt_v2.receipt_id
        evidence["v2_amounts"] = [
            item["amount"] for item in receipt_v2.groups[GROUP_PAGES]["details"]
        ]

        old_exit = OldScalarExit(reader)
        pe_count = await old_exit.read_group_count(GROUP_EMPTY)
        pe_amount = await old_exit.read_amount_alias(GROUP_EMPTY)
        pg_signed_count = await old_exit.read_signed_count(GROUP_PAGES)
        pg_sum = await old_exit.read_amount_sum(GROUP_PAGES)
        evidence["old_scalar_then_current"] = {
            "PE_count": pe_count,
            "PE_amount_raw": pe_amount,
            "PG_signed_count": pg_signed_count,
            "PG_sum": pg_sum,
        }
        require(pe_count == 0, "empty group count stays queryable as scalar 0")
        require(pe_amount is None, "empty group scalar amount stays None")
        require(pg_signed_count == 4, f"PG signed count after commit must be 4, got {pg_signed_count}")
        require(pg_sum == 13, f"PG sum after commit must be 13, got {pg_sum}")
        evidence["telemetry_v1"] = {
            "queries": telemetry_v1.queries,
            "rows": telemetry_v1.rows_returned,
            "max_fragment_rows": telemetry_v1.max_fragment_rows,
        }
        ctx.registry.bind(receipt_v1)
        ctx.registry.bind(receipt_v2)
        return evidence
    finally:
        await reader.disconnect()
        await writer.disconnect()


async def check_batch_recovery(ctx: RunContext) -> dict[str, Any]:
    evidence: dict[str, Any] = {}
    receipt_path = ctx.world.batch_receipt_path
    tracemalloc.start(25)
    try:
        async with Database(ctx.world.url, timeout=30) as database:
            run_one_telemetry = FragmentTelemetry()
            interrupted_error: Optional[BatchInterrupted] = None
            try:
                await run_batch_settlement(
                    database,
                    ctx.world.batch_specs,
                    receipt_path,
                    batch_id=BATCH_ID,
                    page_size=1_000,
                    fail_after_fragments=21,
                    telemetry=run_one_telemetry,
                )
            except BatchInterrupted as exc:
                interrupted_error = exc

            require(interrupted_error is not None, "first batch run must interrupt at fragment 21")
            require(interrupted_error.completed_windows == ["BW00", "BW01"],
                    f"completed={interrupted_error.completed_windows}")
            require(interrupted_error.current_window == "BW02",
                    f"current={interrupted_error.current_window}")

            receipt_at_crash = StatusReceipt.load(receipt_path)
            crash_state = receipt_at_crash.batch or {}
            require(crash_state["completed_windows"] == ["BW00", "BW01"],
                    "checkpoint must persist completed windows")
            require(crash_state["progress"]["BW02"]["detail_count"] == 1_000,
                    "BW02 first fragment must be checkpointed at 1000 rows")
            require(crash_state["fragments_processed"] == 21,
                    "21 fragments must be durable in the checkpoint")
            evidence["crash_receipt_id"] = receipt_at_crash.receipt_id

            async with Database(ctx.world.url, timeout=30) as outage_writer:
                new_bw02_a = await outage_writer.execute(
                    "INSERT INTO details(group_id, window_id, amount, signed) "
                    "VALUES ('G02', 'BW02', 100, 1)"
                )
                new_bw02_b = await outage_writer.execute(
                    "INSERT INTO details(group_id, window_id, amount, signed) "
                    "VALUES ('G02', 'BW02', 200, 1)"
                )
                late_bw00 = await outage_writer.execute(
                    "INSERT INTO details(group_id, window_id, amount, signed) "
                    "VALUES ('G00', 'BW00', 999, 1)"
                )
                evidence["outage_insert_ids"] = [new_bw02_a, new_bw02_b, late_bw00]
                require(
                    await outage_writer.fetch_val(
                        "SELECT COUNT(*) FROM details WHERE window_id='BW02'"
                    ) == 10_002,
                    "outage writer sees 10002 BW02 rows",
                )
                require(
                    await outage_writer.fetch_val(
                        "SELECT COUNT(*) FROM details WHERE window_id='BW00'"
                    ) == 10_001,
                    "outage writer sees 10001 physical BW00 rows",
                )

            resume_telemetry = FragmentTelemetry()
            result = await run_batch_settlement(
                database,
                ctx.world.batch_specs,
                receipt_path,
                batch_id=BATCH_ID,
                page_size=1_000,
                telemetry=resume_telemetry,
            )
            current, peak = tracemalloc.get_traced_memory()
            evidence["memory_trace"] = {"current_mb": round(current / 1048576, 2),
                                       "peak_mb": round(peak / 1048576, 2)}
            require(peak < 128 * 1024 * 1024,
                    f"resume run traced peak {peak} bytes exceeds 128MiB bound")

            require(result.receipt.receipt_id == receipt_at_crash.receipt_id,
                    "recovery must reopen and continue the same receipt")
            require(result.claim.replayed is True, "same receipt must replay its claim")
            require(result.receipt.status == "complete", "batch receipt must complete")

            summaries = result.summaries
            expected = ctx.world.expected

            bw00 = summaries["BW00"]
            require(bw00["detail_count"] == 10_000, "BW00 confirmation frozen at 10000")
            require(bw00["amount_total"] == expected["BW00"].amount_total,
                    "BW00 frozen total must exclude the late 999 row")
            bw02 = summaries["BW02"]
            require(bw02["detail_count"] == 10_002, "BW02 must absorb exactly its 2 new rows")
            require(bw02["amount_total"] == expected["BW02"].amount_total + 300,
                    "BW02 total must include the outage tail amounts 100+200")
            for window_id in ["BW01", "BW03", "BW04", "BW05", "BW06", "BW07"]:
                summary = summaries[window_id]
                want = expected[window_id]
                require(summary["detail_count"] == want.detail_count,
                        f"{window_id} count {summary['detail_count']} != {want.detail_count}")
                require(summary["amount_total"] == want.amount_total,
                        f"{window_id} total mismatch")

            null_window = summaries["BW_NULL"]
            want_null = expected["BW_NULL"]
            require(null_window["detail_count"] == 19_999, "NULL window keeps all 19999 received")
            require(null_window["null_amount_count"] == 1, "NULL window has exactly one NULL")
            require(null_window["non_null_amount_count"] == 19_998, "NULL window non-null count")
            require(null_window["amount_total"] == want_null.amount_total,
                    "NULL amount must be excluded from the window total")
            require(null_window["amount_known"] is True, "other amounts make total known")

            zero_window = summaries["BW_ZERO"]
            require(zero_window["detail_count"] == 1, "zero window has one received detail")
            require(zero_window["zero_amount_count"] == 1, "zero window counts one zero")
            require(zero_window["amount_total"] == 0, "legal zero window total is exactly 0")
            require(zero_window["amount_known"] is True, "legal zero is known, not unknown")
            require(zero_window["total_state"] == "explicit_zero", "zero window explicit_zero")
            require(zero_window["status"] == "settled_zero", "zero window status settled_zero")
            require(null_window["total_state"] != zero_window["total_state"],
                    "NULL window and legal-zero window must be distinguishable")

            null_aggregate = await database.fetch_one(
                AGGREGATE_SQL, {"group_id": "GNULL"}
            )
            zero_aggregate = await database.fetch_one(
                AGGREGATE_SQL, {"group_id": "GZERO"}
            )
            require(int(null_aggregate["detail_count"]) == 19_999, "GNULL aggregate count")
            require(int(null_aggregate["non_null_amount_count"]) == 19_998, "GNULL aggregate non-null")
            require(int(zero_aggregate["detail_count"]) == 1, "GZERO aggregate one row count")
            require(zero_aggregate["amount_total"] == 0, "GZERO aggregate SUM is explicit 0")

            for spec in ctx.world.batch_specs:
                window_id = str(spec["window_id"])
                signoff_count = await read_signoff(database, BATCH_ID, window_id, "signed_count")
                signoff_total = await read_signoff(database, BATCH_ID, window_id, "amount_total")
                require(signoff_count == summaries[window_id]["detail_count"],
                        f"signoff {window_id} count not re-readable via scalar port")
                require(signoff_total == summaries[window_id]["amount_total"],
                        f"signoff {window_id} total not re-readable via scalar port")

            legacy_count = await database.fetch_val(
                "SELECT signed_count FROM signoffs WHERE batch_id=:b AND window_id=:w",
                {"b": LEGACY_BATCH_ID, "w": LEGACY_WINDOW_ID},
                column="signed_count",
            )
            legacy_total = await database.fetch_val(
                "SELECT amount_total FROM signoffs WHERE batch_id=:b AND window_id=:w",
                {"b": LEGACY_BATCH_ID, "w": LEGACY_WINDOW_ID},
                column="amount_total",
            )
            require(legacy_count == 7 and legacy_total == 30,
                    "old-version prior confirmation must remain queryable")

            probe_status = await latest_source_probe_status(database, BATCH_ID)
            probe_rows = await database.fetch_val(
                "SELECT COUNT(*) FROM source_probes WHERE batch_id=:b",
                {"b": BATCH_ID},
            )
            probe_one = await database.fetch_val(
                "SELECT select_one FROM source_probes WHERE batch_id=:b ORDER BY id DESC LIMIT 1",
                {"b": BATCH_ID},
                column="select_one",
            )
            require(probe_status == "ok", f"source probe status={probe_status!r}")
            require(int(probe_rows) >= 3, f"expected probe history rows, got {probe_rows}")
            require(int(probe_one) == 1, "latest source probe select_one must be 1")

            resume_telemetry.assert_bounded(1_000)
            combined_rows = run_one_telemetry.rows_returned + resume_telemetry.rows_returned
            coverage_sum = sum(item["detail_count"] for item in summaries.values())
            require(combined_rows == coverage_sum == 100_002,
                    f"fragment rows {combined_rows}, coverage {coverage_sum}")
            require(resume_telemetry.window_rows["BW00"] == 0,
                    "recovery must not refetch confirmed BW00")
            require(resume_telemetry.window_rows["BW01"] == 0,
                    "recovery must not refetch confirmed BW01")
            require(resume_telemetry.window_rows["BW02"] == 9_002,
                    f"BW02 resume fragment rows={resume_telemetry.window_rows['BW02']}")
            evidence["telemetry"] = {
                "run1_rows": run_one_telemetry.rows_returned,
                "resume_rows": resume_telemetry.rows_returned,
                "combined_rows": combined_rows,
                "coverage_sum": coverage_sum,
                "resume_max_fragment_rows": resume_telemetry.max_fragment_rows,
                "resume_window_rows": resume_telemetry.window_rows,
                "peak_trace_mb": evidence["memory_trace"]["peak_mb"],
            }
            evidence["summaries"] = summaries
            evidence["source_probe"] = {"status": probe_status, "rows": probe_rows, "select_one": probe_one}
            evidence["legacy_signoff"] = {"signed_count": legacy_count, "amount_total": legacy_total}
            ctx.registry.bind(result.receipt)
    finally:
        tracemalloc.stop()
    return evidence


async def check_duplicate_claim(ctx: RunContext) -> dict[str, Any]:
    receipt = StatusReceipt.load(ctx.world.batch_receipt_path)
    async with Database(ctx.world.url, timeout=30) as database:
        replay = await claim_batch(database, BATCH_ID, receipt.receipt_id)
        require(replay.created is False and replay.replayed is True,
                "re-claim with the same receipt must be an idempotent replay")
        claim_total = await count_claims(database, BATCH_ID)
        require(claim_total == 1, f"claim ledger must hold one row, got {claim_total}")

        owner = await database.fetch_val(
            "SELECT receipt_id FROM claims WHERE claim_key=:key",
            {"key": f"claim:{BATCH_ID}"},
            column="receipt_id",
        )
        require(owner == receipt.receipt_id, "claim owner must be the batch receipt")

        foreign = StatusReceipt()
        conflict_raised = False
        try:
            await claim_batch(database, BATCH_ID, foreign.receipt_id)
        except DuplicateClaimError:
            conflict_raised = True
        require(conflict_raised, "a second receipt claiming the same batch must be rejected")
        require(await count_claims(database, BATCH_ID) == 1,
                "rejected claim must not add a ledger row")
        return {
            "owner_receipt_id": owner,
            "replay": dataclasses.asdict(replay),
            "claim_rows": claim_total,
            "foreign_receipt_rejected": conflict_raised,
        }


async def check_parallel_receipts(ctx: RunContext) -> dict[str, Any]:
    database_a = Database(ctx.world.url, timeout=30)
    database_b = Database(ctx.world.url, timeout=30)
    try:
        await database_a.connect()
        await database_b.connect()

        async def export_one(database: Database, label: str) -> StatusReceipt:
            exit_new = NewStructuredExit(database, store=ctx.store)
            receipt = await exit_new.build_report(["GZERO"])
            ctx.registry.bind(receipt)
            receipt.source["export_label"] = label
            ctx.store.save(receipt)
            return receipt

        receipt_a, receipt_b = await asyncio.gather(
            export_one(database_a, "parallel-a"),
            export_one(database_b, "parallel-b"),
        )
        validate_receipt_isolation(receipt_a, receipt_b)

        reopened_a = ctx.store.load(receipt_a.receipt_id)
        reopened_b = ctx.store.load(receipt_b.receipt_id)
        require(reopened_a.export_id == receipt_a.export_id, "store resolves A to A export")
        require(reopened_b.export_id == receipt_b.export_id, "store resolves B to B export")
        require(ctx.registry.get(receipt_a.receipt_id) is receipt_a, "registry binds A object")
        require(ctx.registry.get_for_export(receipt_b.export_id) is receipt_b,
                "registry export lookup binds B")
        require(ctx.registry.get(receipt_a.receipt_id).receipt_id != receipt_b.receipt_id,
                "registry ids never alias")
        return {
            "receipt_a": {"receipt_id": receipt_a.receipt_id, "export_id": receipt_a.export_id},
            "receipt_b": {"receipt_id": receipt_b.receipt_id, "export_id": receipt_b.export_id},
            "identical_group_payload": receipt_a.groups["GZERO"],
            "store_files": [
                str(ctx.store.path_for(receipt_a.receipt_id).name),
                str(ctx.store.path_for(receipt_b.receipt_id).name),
            ],
        }
    finally:
        await database_a.disconnect()
        await database_b.disconnect()


async def check_mutation_probes(ctx: RunContext) -> dict[str, Any]:
    probes: list[dict[str, Any]] = []

    async with Database(ctx.world.url, timeout=30) as database:
        mutant_c_group = await mutant_empty_aggregate_as_detail(database, GROUP_C)
        caught = False
        try:
            validate_c_group(mutant_c_group)
        except CheckFailure:
            caught = True
        require(caught, "mutant 'empty aggregate as signed detail' escaped the regression")
        probes.append({
            "failure_class": "empty_aggregate_mistaken_for_signed_detail",
            "mutant": "mutant_empty_aggregate_as_detail",
            "caught": caught,
            "detector": "validate_c_group",
        })

    mutation_dir = ctx.world.workdir / "mutation"
    mutation_dir.mkdir(parents=True, exist_ok=True)
    mutant_pages = await mutant_cross_version_pages(str(mutation_dir / "mutant_pages.db"))
    caught_pages = False
    try:
        validate_page_report(
            StatusReceipt(groups=mutant_pages["groups"], pages=mutant_pages["pages"]),
            [1, 2, 3],
            group_id="MP",
        )
    except CheckFailure:
        caught_pages = True
    require(caught_pages, "mutant 'cross-version page stitching' escaped the regression")
    probes.append({
        "failure_class": "cross_version_page_supplementation",
        "mutant": "mutant_cross_version_pages",
        "observed_amounts": mutant_pages["amounts"],
        "caught": caught_pages,
        "detector": "validate_page_report",
    })

    ledger = BuggyClaimLedger()
    ledger.claim("claim:MUT", "rcpt_first")
    ledger.claim("claim:MUT", "rcpt_second")
    caught_claim = False
    try:
        validate_single_claim_rows(ledger.rows, "claim:MUT")
    except CheckFailure:
        caught_claim = True
    require(caught_claim, "mutant 'duplicate re-claim' escaped the regression")
    probes.append({
        "failure_class": "duplicate_reclaim",
        "mutant": "BuggyClaimLedger",
        "ledger_rows": len(ledger.rows),
        "caught": caught_claim,
        "detector": "validate_single_claim_rows",
    })

    mutant_zero = mutant_shared_alias_scalar_value()
    caught_zero = False
    try:
        validate_scalar_zero_cell(mutant_zero["amount_raw"], mutant_zero["amount_cell"])
    except CheckFailure:
        caught_zero = True
    require(caught_zero, "mutant 'legal zero cleaned to blank' escaped the regression")
    probes.append({
        "failure_class": "legal_zero_lost_to_cleanup_or_alias",
        "mutant": "mutant_shared_alias_scalar_value",
        "observed_cell": mutant_zero["amount_cell"],
        "caught": caught_zero,
        "detector": "validate_scalar_zero_cell",
    })

    return {"probes": probes}


# ---------------------------------------------------------------------------
# Exit artifact emission (the two report exits, separately serialised)
# ---------------------------------------------------------------------------


OLD_ARTIFACT_GROUPS = [
    GROUP_A, GROUP_B, GROUP_C, GROUP_ALIAS_SCALAR,
    GROUP_ALIAS_MULTI, GROUP_EMPTY, GROUP_PAGES,
]


async def emit_old_scalar_output(world: World) -> dict[str, Any]:
    output: dict[str, Any] = {"exit": "scalar", "port": "databases.Database.fetch_val", "groups": {}}
    async with Database(world.url, timeout=30) as database:
        old_exit = OldScalarExit(database)
        for group_id in OLD_ARTIFACT_GROUPS:
            output["groups"][group_id] = (await old_exit.build_group_report(group_id)).to_dict()
        output["batch_signoffs"] = {}
        for spec in world.batch_specs:
            window_id = str(spec["window_id"])
            output["batch_signoffs"][window_id] = {
                "signed_count": await read_signoff(database, BATCH_ID, window_id, "signed_count"),
                "amount_total": await read_signoff(database, BATCH_ID, window_id, "amount_total"),
            }
        output["legacy_confirmation"] = {
            "signed_count": await database.fetch_val(
                "SELECT signed_count FROM signoffs WHERE batch_id=:b AND window_id=:w",
                {"b": LEGACY_BATCH_ID, "w": LEGACY_WINDOW_ID},
                column="signed_count",
            ),
            "source_probe_status": await latest_source_probe_status(database, BATCH_ID),
        }
    path = world.artifacts_dir / "old_scalar_output.json"
    path.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"path": str(path), "output": output}


async def emit_structured_output(world: World) -> dict[str, Any]:
    receipt = StatusReceipt(exit="structured", status="complete")
    receipt.source = {"role": "structured_settlement_exit", "database": world.db_path.name}
    async with Database(world.url, timeout=30) as database:
        exit_new = NewStructuredExit(database)
        for group_id in [GROUP_A, GROUP_B, GROUP_C, GROUP_ALIAS_MULTI, "GZERO"]:
            settlement = await exit_new.build_group_settlement(group_id)
            receipt.groups[group_id] = settlement.to_dict()
        batch_path = world.batch_receipt_path
        if batch_path.exists():
            batch_receipt = StatusReceipt.load(batch_path)
            receipt.batch = {
                "batch_id": BATCH_ID,
                "receipt_id": batch_receipt.receipt_id,
                "status": batch_receipt.status,
                "window_summaries": batch_receipt.batch.get("summaries", {}),
            }
    path = world.artifacts_dir / "structured_settlement_output.json"
    receipt.write_to(path)
    document = receipt.to_dict()
    return {"path": str(path), "receipt_path": str(path), "output": document}


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

CHECK_SPECS = [
    ("scalar_contract", "旧标量出口：原始 None / 0 契约", ["scalar"], check_scalar_contract),
    ("scenario_a_zero", "A：已签收金额 0，结算显式记零", ["scalar", "structured"], check_scenario_a),
    ("scenario_b_null", "B：一条金额 NULL，保留明细与未知", ["structured"], check_scenario_b),
    ("scenario_c_empty_aggregate", "C：零明细 vs 计数 0 的聚合行", ["structured"], check_scenario_c),
    ("alias_dual_exit", "同名 amount 并发分属两个出口，零不丢失", ["scalar", "structured"], check_alias_dual_exit),
    ("cross_version_pages", "跨连接补页：首页快照锁定，下一次报告见 7", ["scalar", "structured"], check_cross_version_pages),
    ("batch_100k_recovery", "10 万条分段结算、恢复边界与内存片段", ["scalar", "structured"], check_batch_recovery),
    ("duplicate_claim", "重复重领幂等与回执身份冲突", ["scalar", "structured"], check_duplicate_claim),
    ("parallel_receipts", "并行导出数值相同也不串用回执", ["structured"], check_parallel_receipts),
    ("mutation_failure_detection", "三类失败的变异捕获自检", ["scalar", "structured"], check_mutation_probes),
]


async def run_regression(
    workdir: Optional[str | pathlib.Path] = None,
    *,
    run_mutations: bool = True,
    emit_artifacts: bool = True,
) -> RegressionOutcome:
    world = create_world(workdir)
    ctx = RunContext(
        world=world,
        store=ReceiptStore(world.receipts_dir),
        registry=ReceiptRegistry(),
    )
    results: list[CheckResult] = []

    for check_id, title, exits, coro_func in CHECK_SPECS:
        if check_id == "mutation_failure_detection" and not run_mutations:
            continue
        try:
            evidence = await coro_func(ctx)
            results.append(CheckResult(check_id, title, exits, True, evidence=evidence or {}))
        except BaseException as exc:  # noqa: BLE001 - regression reports every failure
            results.append(
                CheckResult(
                    check_id=check_id,
                    title=title,
                    exits=exits,
                    passed=False,
                    evidence={},
                    error=f"{type(exc).__name__}: {exc}",
                )
            )

    artifact_files: dict[str, str] = {}
    if emit_artifacts and all(result.passed for result in results):
        old_artifact = await emit_old_scalar_output(world)
        structured_artifact = await emit_structured_output(world)
        artifact_files["old_scalar"] = old_artifact["path"]
        artifact_files["structured"] = structured_artifact["path"]

    outcome = RegressionOutcome(
        workdir=world.workdir, results=results, artifact_files=artifact_files
    )
    outcome.write_json(world.artifacts_dir / "regression_result.json")
    return outcome


def format_console_report(outcome: RegressionOutcome) -> str:
    lines: list[str] = []
    lines.append("=" * 78)
    lines.append("GSB1109-PERSONAL-63101  settlement report regression (real SQLite + databases)")
    lines.append(f"workdir: {outcome.workdir}")
    lines.append("-" * 78)
    for result in outcome.results:
        marker = "PASS" if result.passed else "FAIL"
        lines.append(f"[{marker}] {result.check_id:<32} {result.title}")
        if not result.passed:
            lines.append(f"        error: {result.error}")
    lines.append("-" * 78)
    passed = sum(1 for result in outcome.results if result.passed)
    lines.append(f"checks: {passed}/{len(outcome.results)} passed")
    if outcome.artifact_files:
        for label, path in outcome.artifact_files.items():
            lines.append(f"artifact {label}: {path}")
    result_json = outcome.workdir / "artifacts" / "regression_result.json"
    lines.append(f"machine report: {result_json}")
    lines.append("=" * 78)
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="Run the settlement two-exit local regression against real SQLite."
    )
    parser.add_argument("--workdir", help="Directory for the database, receipts and artifacts.")
    parser.add_argument("--json", dest="json_path", help="Write the machine-readable result JSON here.")
    parser.add_argument("--no-mutations", action="store_true", help="Skip negative-control mutants.")
    parser.add_argument(
        "--emit-only",
        choices=["scalar", "structured"],
        help="Only emit one exit's artifact from the seeded world and exit.",
    )
    args = parser.parse_args(argv)

    if args.emit_only:
        workdir = pathlib.Path(args.workdir) if args.workdir else pathlib.Path(
            tempfile.mkdtemp(prefix="gsb-settlement-emit-")
        )
        world = create_world(workdir)
        if args.emit_only == "scalar":
            emitted = asyncio.run(emit_old_scalar_output(world))
        else:
            emitted = asyncio.run(emit_structured_output(world))
        print(f"Emitted {args.emit_only} exit artifact: {emitted['path']}")
        return 0

    outcome = asyncio.run(
        run_regression(args.workdir, run_mutations=not args.no_mutations)
    )
    print(format_console_report(outcome))
    if args.json_path:
        outcome.write_json(pathlib.Path(args.json_path))
        print(f"JSON result written: {args.json_path}")
    return 0 if outcome.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
