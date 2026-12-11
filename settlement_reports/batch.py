"""100,000-row segmented settlement runner with reopenable checkpoints.

The batch is processed window by window and keyset fragment by fragment.  A
checkpoint receipt is atomically rewritten after every folded fragment, so an
interrupted run resumes from the last consumed id instead of re-processing a
window.  Completed windows are protected by immutable ``signoffs`` rows and
are never read again on recovery; data committed during the outage can only
enter the still-pending tail of the interrupted window.

A ``claims`` ledger makes re-claim idempotent for the same receipt and rejects
a second receipt trying to claim the same batch key.
"""

from __future__ import annotations

import dataclasses
import pathlib
from typing import Any, Optional

from databases import Database

from .model import utc_now_iso
from .pagination import FragmentTelemetry, KeySetFragmentReader, WindowAccumulator
from .receipt import StatusReceipt
from .schema import BATCH_ID


class BatchInterrupted(RuntimeError):
    def __init__(
        self,
        *,
        batch_id: str,
        fragments_processed: int,
        completed_windows: list[str],
        current_window: Optional[str],
        receipt_path: pathlib.Path,
    ) -> None:
        self.batch_id = batch_id
        self.fragments_processed = fragments_processed
        self.completed_windows = completed_windows
        self.current_window = current_window
        self.receipt_path = receipt_path
        super().__init__(
            f"Batch {batch_id} interrupted after {fragments_processed} fragments "
            f"(completed={completed_windows}, current={current_window})"
        )


class DuplicateClaimError(RuntimeError):
    pass


@dataclasses.dataclass
class ClaimOutcome:
    claim_key: str
    batch_id: str
    receipt_id: str
    created: bool
    replayed: bool


@dataclasses.dataclass
class BatchResult:
    receipt: StatusReceipt
    receipt_path: pathlib.Path
    telemetry: FragmentTelemetry
    claim: ClaimOutcome
    summaries: dict[str, dict[str, Any]]
    fragments_this_run: int
    interrupted: bool = False


def claim_key_for(batch_id: str) -> str:
    return f"claim:{batch_id}"


async def claim_batch(
    database: Database, batch_id: str, receipt_id: str
) -> ClaimOutcome:
    """Claim (or idempotently replay) a batch under a stable claim key."""
    claim_key = claim_key_for(batch_id)
    existing = await database.fetch_one(
        "SELECT receipt_id, status FROM claims WHERE claim_key = :key",
        {"key": claim_key},
    )
    if existing is not None:
        owner_receipt_id = existing["receipt_id"]
        if owner_receipt_id == receipt_id:
            return ClaimOutcome(
                claim_key=claim_key,
                batch_id=batch_id,
                receipt_id=receipt_id,
                created=False,
                replayed=True,
            )
        raise DuplicateClaimError(
            f"Claim {claim_key} is already held by receipt {owner_receipt_id}, "
            f"refusing receipt {receipt_id}"
        )

    now = utc_now_iso()
    await database.execute(
        """
        INSERT INTO claims(claim_key, batch_id, receipt_id, status, created_at, updated_at)
        VALUES (:key, :batch_id, :receipt_id, 'claimed', :now, :now)
        """,
        {
            "key": claim_key,
            "batch_id": batch_id,
            "receipt_id": receipt_id,
            "now": now,
        },
    )
    return ClaimOutcome(
        claim_key=claim_key,
        batch_id=batch_id,
        receipt_id=receipt_id,
        created=True,
        replayed=False,
    )


async def count_claims(database: Database, batch_id: str) -> int:
    return await database.fetch_val(
        "SELECT COUNT(*) FROM claims WHERE claim_key = :key",
        {"key": claim_key_for(batch_id)},
    )


async def probe_source_connection(database: Database, batch_id: str) -> dict[str, Any]:
    """Real round-trip status probe through the scalar read port."""
    select_one = await database.fetch_val("SELECT 1")
    sqlite_version = await database.fetch_val("SELECT sqlite_version()")
    probed_at = utc_now_iso()
    await database.execute(
        """
        INSERT INTO source_probes(batch_id, probed_at, select_one, sqlite_version, status)
        VALUES (:batch_id, :probed_at, :select_one, :sqlite_version, 'ok')
        """,
        {
            "batch_id": batch_id,
            "probed_at": probed_at,
            "select_one": int(select_one),
            "sqlite_version": str(sqlite_version),
        },
    )
    return {
        "batch_id": batch_id,
        "probed_at": probed_at,
        "select_one": select_one,
        "sqlite_version": str(sqlite_version),
        "status": "ok",
    }


async def latest_source_probe_status(database: Database, batch_id: str) -> Optional[str]:
    return await database.fetch_val(
        "SELECT status FROM source_probes WHERE batch_id = :batch_id "
        "ORDER BY id DESC LIMIT 1",
        {"batch_id": batch_id},
    )


_SIGNOFF_COLUMNS = {"signed_count", "amount_total", "amount_known", "has_null_amount"}


async def read_signoff(
    database: Database, batch_id: str, window_id: str, column: str = "signed_count"
) -> Any:
    if column not in _SIGNOFF_COLUMNS:
        raise ValueError(f"Unsupported signoff column: {column}")
    return await database.fetch_val(
        f"SELECT {column} FROM signoffs WHERE batch_id = :batch_id AND window_id = :window_id",
        {"batch_id": batch_id, "window_id": window_id},
        column=column,
    )


async def _write_signoff(database: Database, batch_id: str, summary: dict[str, Any]) -> None:
    window_id = summary["window_id"]
    existing = await database.fetch_val(
        "SELECT receipt_id FROM signoffs WHERE batch_id = :batch_id AND window_id = :window_id",
        {"batch_id": batch_id, "window_id": window_id},
        column="receipt_id",
    )
    if existing is not None:
        return
    await database.execute(
        """
        INSERT INTO signoffs(
            batch_id, window_id, group_id, signed_count, amount_total,
            amount_known, has_null_amount, receipt_id, confirmed_at
        ) VALUES (
            :batch_id, :window_id, :group_id, :signed_count, :amount_total,
            :amount_known, :has_null_amount, :receipt_id, :confirmed_at
        )
        """,
        {
            "batch_id": batch_id,
            "window_id": window_id,
            "group_id": summary["group_id"],
            "signed_count": summary["detail_count"],
            "amount_total": summary["amount_total"],
            "amount_known": 1 if summary["amount_known"] else 0,
            "has_null_amount": 1 if summary["null_amount_count"] > 0 else 0,
            "receipt_id": summary["receipt_id"],
            "confirmed_at": utc_now_iso(),
        },
    )


def _load_or_create_receipt(receipt_path: pathlib.Path, batch_id: str) -> StatusReceipt:
    if receipt_path.exists():
        receipt = StatusReceipt.load(receipt_path)
        state = receipt.batch or {}
        if state.get("batch_id") != batch_id:
            raise ValueError(
                f"Receipt {receipt_path} belongs to batch {state.get('batch_id')!r}, "
                f"not {batch_id!r}"
            )
        return receipt

    receipt = StatusReceipt(status="partial")
    receipt.batch = {
        "batch_id": batch_id,
        "claim_key": claim_key_for(batch_id),
        "created_at": utc_now_iso(),
        "completed_windows": [],
        "progress": {},
        "summaries": {},
        "fragments_processed": 0,
        "interruptions": 0,
    }
    receipt.source = {"role": "segmented_batch_settlement", "batch_id": batch_id}
    receipt.write_to(receipt_path)
    return receipt


async def run_batch_settlement(
    database: Database,
    specs: list[dict[str, Any]],
    receipt_path: pathlib.Path,
    *,
    batch_id: str = BATCH_ID,
    page_size: int = 1_000,
    fail_after_fragments: Optional[int] = None,
    telemetry: Optional[FragmentTelemetry] = None,
    probe: bool = True,
) -> BatchResult:
    receipt_path = pathlib.Path(receipt_path)
    receipt = _load_or_create_receipt(receipt_path, batch_id)
    state = receipt.batch or {}
    telemetry = telemetry or FragmentTelemetry()
    reader = KeySetFragmentReader(database, telemetry)

    claim = await claim_batch(database, batch_id, receipt.receipt_id)

    if probe:
        await probe_source_connection(database, batch_id)

    completed: list[str] = list(state.get("completed_windows", []))
    progress_state: dict[str, dict[str, int]] = state.setdefault("progress", {})
    summaries_state: dict[str, dict[str, Any]] = state.setdefault("summaries", {})
    fragments_total = int(state.get("fragments_processed", 0))
    fragments_this_run = 0

    for spec in specs:
        window_id = str(spec["window_id"])
        group_id = str(spec["group_id"])

        if window_id in completed:
            telemetry.window_queries.setdefault(window_id, 0)
            telemetry.window_rows.setdefault(window_id, 0)
            continue

        prior = progress_state.get(window_id)
        accumulator = (
            WindowAccumulator.from_progress(window_id, group_id, prior)
            if prior
            else WindowAccumulator(window_id=window_id, group_id=group_id)
        )
        cursor = accumulator.last_detail_id

        while True:
            fragment = await reader.next_fragment(
                group_id, cursor, page_size, window_id=window_id
            )
            if not fragment:
                break

            accumulator.fold(fragment)
            cursor = accumulator.last_detail_id
            fragments_this_run += 1
            fragments_total += 1

            progress_state[window_id] = accumulator.progress()
            state["fragments_processed"] = fragments_total
            receipt.status = "partial"
            receipt.write_to(receipt_path)

            if (
                fail_after_fragments is not None
                and fragments_this_run >= fail_after_fragments
            ):
                state["interruptions"] = int(state.get("interruptions", 0)) + 1
                receipt.write_to(receipt_path)
                raise BatchInterrupted(
                    batch_id=batch_id,
                    fragments_processed=fragments_total,
                    completed_windows=completed,
                    current_window=window_id,
                    receipt_path=receipt_path,
                )

        summary = accumulator.summary_dict(receipt.receipt_id)
        summaries_state[window_id] = summary
        await _write_signoff(database, batch_id, summary)
        completed.append(window_id)
        state["completed_windows"] = completed
        receipt.status = "partial" if len(completed) < len(specs) else "complete"
        receipt.write_to(receipt_path)

    if probe:
        await probe_source_connection(database, batch_id)

    return BatchResult(
        receipt=receipt,
        receipt_path=receipt_path,
        telemetry=telemetry,
        claim=claim,
        summaries=summaries_state,
        fragments_this_run=fragments_this_run,
        interrupted=False,
    )
