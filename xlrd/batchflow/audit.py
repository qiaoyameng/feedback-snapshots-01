"""Cross-check logs and real artifacts against batch state and receipts."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .model import read_json, read_jsonl, safe_name, sha256_file, utc_now_iso


def _check(name: str, ok: bool, detail: str = "") -> dict[str, Any]:
    return {"name": name, "ok": bool(ok), "detail": detail}


def run_audit(flow: Any) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    problems: list[str] = []

    def record(check: dict[str, Any]) -> None:
        checks.append(check)
        if not check["ok"]:
            problems.append("%s: %s" % (check["name"], check["detail"]))

    workdir = Path(flow.workdir)
    state = flow.state
    deliveries = flow.deliveries
    receiver = flow.receiver
    store = flow.pages
    ledger = flow.resources

    events = flow.events.read()
    seqs = [int(record.get("seq", 0)) for record in events]
    expected = list(range(1, len(seqs) + 1))
    record(_check(
        "event-log-sequence",
        seqs == expected,
        "seq gaps or duplicates: %r" % (seqs if seqs != expected else "contiguous"),
    ))

    resource_records = read_jsonl(ledger.path)
    max_resident = max(
        (int(record.get("resident", 0) or 0) for record in resource_records),
        default=0,
    )
    limit = int(ledger.resident_limit)
    record(_check(
        "resident-page-bound",
        max_resident <= limit,
        "max resident complete pages=%d, limit=%d" % (max_resident, limit),
    ))

    missing_page_files = []
    bad_origin = []
    for page_key, meta in state.get("pages", {}).items():
        data_path = store.data_path(page_key)
        if not data_path.exists():
            missing_page_files.append(page_key)
            continue
        origin_name = meta.get("origin_artifact")
        if origin_name:
            origin_path = store.origin_dir / origin_name
            if not origin_path.exists():
                bad_origin.append("%s(missing origin)" % page_key)
            elif sha256_file(origin_path) != meta.get("sha256"):
                bad_origin.append("%s(checksum mismatch)" % page_key)
    record(_check(
        "page-artifacts-present",
        not missing_page_files and not bad_origin,
        "missing data=%s; bad origin=%s" % (missing_page_files, bad_origin),
    ))

    intake_ledger_path = store.root / "intake_receipts.jsonl"
    intake_records = read_jsonl(intake_ledger_path) if intake_ledger_path.exists() else []
    intake_keys = {str(record.get("page_key")) for record in intake_records}
    missing_intake_receipts = [
        key for key in state.get("pages", {}) if key not in intake_keys
    ]
    missing_receipt_files = [
        key for key in state.get("pages", {})
        if not (store.root / "receipts" / ("%s.receipt.json" % safe_name(key, "page"))).exists()
    ]
    record(_check(
        "intake-receipts-present",
        not missing_intake_receipts and not missing_receipt_files,
        "ledger missing=%s; receipt files missing=%s; ledger records=%d"
        % (missing_intake_receipts, missing_receipt_files, len(intake_records)),
    ))

    coverage_mismatches = []
    for batch_id, batch_state in state.get("batches", {}).items():
        coverage = flow.coverage(batch_id)
        stored_missing = {page.get("page_key") for page in batch_state.get("missing_pages", [])}
        actual_missing = {page["page_key"] for page in coverage["pages"] if not page["present"]}
        if stored_missing != actual_missing:
            coverage_mismatches.append(
                "%s stored=%s actual=%s" % (batch_id, sorted(stored_missing), sorted(actual_missing))
            )
    record(_check(
        "batch-coverage-consistent",
        not coverage_mismatches,
        "; ".join(coverage_mismatches) or "all batch coverage matches page registry",
    ))

    list_ids = [entry.get("batch_id") for entry in deliveries.values()]
    unique_ids = list(deliveries.keys())
    duplicate_rows = len(list_ids) != len(set(list_ids)) or len(unique_ids) != len(deliveries)
    delivered_states = [
        bid for bid, batch_state in state.get("batches", {}).items()
        if batch_state.get("state") == "delivered"
    ]
    missing_list_rows = [bid for bid in delivered_states if bid not in deliveries]
    extra_list_rows = [bid for bid in deliveries if bid not in state.get("batches", {})]
    record(_check(
        "delivery-list-unique",
        not duplicate_rows and not missing_list_rows and not extra_list_rows,
        "duplicate=%s missing_rows=%s extra_rows=%s"
        % (duplicate_rows, missing_list_rows, extra_list_rows),
    ))

    receipt_problems = []
    for batch_id, entry in deliveries.items():
        receipt = entry.get("receipt") or {}
        on_station = receiver.query(batch_id)
        if on_station is None:
            receipt_problems.append("%s: no persistent receipt on receiver" % batch_id)
            continue
        if on_station.get("receipt_id") != receipt.get("receipt_id"):
            receipt_problems.append("%s: receipt id mismatch" % batch_id)
        if on_station.get("digest") != entry.get("digest"):
            receipt_problems.append("%s: digest mismatch between list and receipt" % batch_id)
        if entry.get("state") != "delivered":
            receipt_problems.append("%s: list state is %r" % (batch_id, entry.get("state")))
    record(_check(
        "delivery-receipts-match",
        not receipt_problems,
        "; ".join(receipt_problems) or "every delivery row has a matching station receipt",
    ))

    orphan_receipts = []
    for receipt_data in receiver.all_receipts():
        batch_id = receipt_data.get("batch_id")
        if batch_id not in deliveries:
            orphan_receipts.append(batch_id)
    record(_check(
        "receipts-all-listed",
        not orphan_receipts,
        "receipts without delivery list row: %s" % orphan_receipts,
    ))

    bundle_problems = []
    for batch_id, batch_state in state.get("batches", {}).items():
        artifact_dir = batch_state.get("artifact_dir")
        digest = batch_state.get("digest")
        if not artifact_dir or not digest:
            continue
        bundle_path = Path(artifact_dir) / "bundle.json"
        if not bundle_path.exists():
            bundle_problems.append("%s: bundle.json missing" % batch_id)
            continue
        if sha256_file(bundle_path) != digest:
            bundle_problems.append("%s: bundle digest changed" % batch_id)
    record(_check(
        "batch-bundles-intact",
        not bundle_problems,
        "; ".join(bundle_problems) or "all built batch bundles verify",
    ))

    dispatch_files = list((workdir / "outbox" / "dispatches").glob("*.json")) if (workdir / "outbox" / "dispatches").exists() else []
    bad_dispatch = []
    for path in dispatch_files:
        record_data = read_json(path)
        if not isinstance(record_data, dict) or not record_data.get("dispatch_id"):
            bad_dispatch.append(path.name)
    record(_check(
        "dispatch-records-valid",
        not bad_dispatch,
        "malformed dispatch records: %s" % bad_dispatch,
    ))

    report = {
        "ok": not problems,
        "generated_at": utc_now_iso(),
        "workdir": str(workdir),
        "counts": {
            "events": len(events),
            "resource_records": len(resource_records),
            "max_resident": max_resident,
            "resident_limit": limit,
            "pages": len(state.get("pages", {})),
            "batches": len(state.get("batches", {})),
            "deliveries": len(deliveries),
            "receiver_receipts": len(receiver.all_receipts()),
            "dispatch_records": len(dispatch_files),
        },
        "checks": checks,
        "problems": problems,
    }
    return report
