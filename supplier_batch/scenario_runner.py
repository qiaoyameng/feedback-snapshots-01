"""End-to-end choreography for the GSB1109-PERSONAL-62849 scenario.

``run_narrative`` performs the exact story from the task statement inside one
process (the B "commit but ack lost" beat is injected with a hook that raises
after the commit). The standalone example under ``examples/`` runs the same
story across real subprocesses with ``os._exit`` at the crash boundary and
reuses :func:`run_phase2` for the restart half.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import scenario_data as data
from .errors import OuterAckLost
from .importer import SupplierBatchImporter


@dataclass
class NarrativePaths:
    workdir: Path
    db_path: Path
    archive_dir: Path
    incoming_path: Path
    v1_archive_path: Path


@dataclass
class Phase2Outcome:
    paths: NarrativePaths
    recovery: dict[str, Any]
    redo_results: list[dict[str, Any]]
    v2_results: dict[str, dict[str, Any]]
    audit: dict[str, Any]
    checks: list[dict[str, Any]] = field(default_factory=list)
    passed: bool = False
    importer: SupplierBatchImporter | None = None

    def close(self) -> None:
        if self.importer is not None:
            self.importer.close()


@dataclass
class NarrativeResult:
    paths: NarrativePaths
    crash_caught: bool
    crash_error: str | None
    phase2: Phase2Outcome
    checks: list[dict[str, Any]] = field(default_factory=list)
    passed: bool = False

    @property
    def recovery(self) -> dict[str, Any]:
        return self.phase2.recovery

    @property
    def redo_results(self) -> list[dict[str, Any]]:
        return self.phase2.redo_results

    @property
    def v2_results(self) -> dict[str, dict[str, Any]]:
        return self.phase2.v2_results

    @property
    def audit(self) -> dict[str, Any]:
        return self.phase2.audit

    def close(self) -> None:
        self.phase2.close()


def prepare_workdir(workdir: str | Path) -> NarrativePaths:
    workdir = Path(workdir)
    incoming_dir = workdir / "incoming"
    incoming_dir.mkdir(parents=True, exist_ok=True)
    archive_dir = workdir / "archive"
    archive_dir.mkdir(parents=True, exist_ok=True)
    db_path = workdir / "state" / "supplier.db"
    incoming_path = incoming_dir / data.PATH_BASENAME
    data.write_v1_bundle(incoming_path, bad_c=True)
    v1_archive_path = (
        archive_dir / "originals" / data.FILE_ID / "v1" / data.PATH_BASENAME
    )
    return NarrativePaths(
        workdir=workdir,
        db_path=db_path,
        archive_dir=archive_dir,
        incoming_path=incoming_path,
        v1_archive_path=v1_archive_path,
    )


def _check(checks: list[dict[str, Any]], name: str, ok: bool, detail: str = "") -> bool:
    checks.append({"name": name, "ok": bool(ok), "detail": detail})
    return bool(ok)


def run_phase2(paths: NarrativePaths) -> Phase2Outcome:
    """Restart reconciliation, v1 redo from archive and the full v2 choreography."""
    checks: list[dict[str, Any]] = []
    imp2 = SupplierBatchImporter(paths.db_path, paths.archive_dir)

    recovery = imp2.recover()

    # Redo the unfinished v1 edition from the preserved original file.
    redo_results = [r.to_dict() for r in imp2.import_file(paths.v1_archive_path)]
    redo_by_block = {r["block_id"]: r for r in redo_results}

    # v2 now sits at the same path: register it as a brand-new edition.
    imp2.register_file(paths.incoming_path)

    v2_a = imp2.process_block(
        data.FILE_ID, "v2", "A", rows=data.A_ROWS, digest=data.DIGEST_A
    )
    v2_stale_b = imp2.process_block(
        data.FILE_ID, "v2", "B", rows=data.B_V1_ROWS, digest=data.DIGEST_B_V1
    )
    v2_b = imp2.process_block(
        data.FILE_ID, "v2", "B", rows=data.B_V2_ROWS, digest=data.DIGEST_B_V2
    )
    v2_c = imp2.process_block(
        data.FILE_ID, "v2", "C", rows=data.C_V2_ROWS, digest=data.DIGEST_C_V2
    )

    audit = imp2.audit_report(data.FILE_ID)
    receipts = audit["receipts"]
    v1_receipts = [r for r in receipts if r["version"] == "v1"]
    v1_a_rcpt = next((r for r in v1_receipts if r["block_id"] == "A"), None)
    v1_b_rcpt = next((r for r in v1_receipts if r["block_id"] == "B"), None)
    v1_c_rcpt = next((r for r in v1_receipts if r["block_id"] == "C"), None)

    _check(
        checks,
        "v1/A landed with one processed receipt",
        v1_a_rcpt is not None
        and v1_a_rcpt["action"] == "processed"
        and v1_a_rcpt["row_count"] == 2,
    )
    _check(
        checks,
        "v1/B committed exactly once with one processed receipt",
        v1_b_rcpt is not None
        and v1_b_rcpt["action"] == "processed"
        and v1_b_rcpt["row_count"] == 2,
    )
    _check(checks, "v1/C has no success receipt", v1_c_rcpt is None)
    coord_counts = imp2.store._dicts(
        """
        SELECT version, block_id, COUNT(*) AS n
        FROM sb_receipts WHERE file_id = ? AND version = 'v1'
        GROUP BY version, block_id
        """,
        (data.FILE_ID,),
    )
    _check(
        checks,
        "v1 A/B each have exactly one receipt row",
        {row["block_id"]: row["n"] for row in coord_counts} == {"A": 1, "B": 1},
        json.dumps(coord_counts, ensure_ascii=False),
    )

    confirmed_coords = {(e["version"], e["block_id"]) for e in recovery.confirmed}
    _check(
        checks,
        "restart reconciles v1 A and B as committed",
        {("v1", "A"), ("v1", "B")} <= confirmed_coords,
        json.dumps(sorted(confirmed_coords), ensure_ascii=False),
    )

    v1_pending = [p for p in audit["pending"] if p["version"] == "v1"]
    c_pending = next((p for p in v1_pending if p["block_id"] == "C"), None)
    _check(
        checks,
        "v1/C keeps one pending record with original bad value",
        c_pending is not None
        and c_pending["bad_value"] == "面议"
        and "面议" in c_pending["original_payload_json"]
        and c_pending["status"] == "pending"
        and len([p for p in v1_pending if p["block_id"] == "C"]) == 1,
        json.dumps(c_pending, ensure_ascii=False) if c_pending else "missing",
    )
    _check(
        checks,
        "redo of archived v1 C fails again and is captured",
        redo_by_block.get("C", {}).get("outcome") == "conversion_failed"
        and "面议" in (redo_by_block.get("C", {}).get("error") or ""),
        str(redo_by_block.get("C")),
    )
    _check(
        checks,
        "redo of v1 A/B is idempotent (already_confirmed)",
        redo_by_block.get("A", {}).get("outcome") == "already_confirmed"
        and redo_by_block.get("B", {}).get("outcome") == "already_confirmed",
        json.dumps(redo_results, ensure_ascii=False),
    )

    _check(
        checks,
        "v2/A reuses v1/A identical block",
        v2_a.outcome == "reused"
        and v2_a.source_receipt_id == v1_a_rcpt["receipt_id"]
        and v2_a.receipt_id is not None,
        f"source={v2_a.source_receipt_id}",
    )
    _check(
        checks,
        "reuse audit records exactly one old-block use",
        len(audit["reuse"]) == 1
        and audit["reuse"][0]["version"] == "v2"
        and audit["reuse"][0]["block_id"] == "A"
        and audit["reuse"][0]["source_version"] == "v1"
        and audit["reuse"][0]["source_block_id"] == "A",
        json.dumps(audit["reuse"], ensure_ascii=False, default=str),
    )

    stale_delivery = next(
        (
            d
            for d in audit["deliveries"]
            if d["version"] == "v2"
            and d["block_id"] == "B"
            and d["outcome"] == "digest_mismatch"
        ),
        None,
    )
    v2_b_old_receipt = next(
        (
            r
            for r in receipts
            if r["version"] == "v2"
            and r["block_id"] == "B"
            and r["digest"] == data.DIGEST_B_V1
        ),
        None,
    )
    _check(
        checks,
        "stale v2/B old-content retransmit rejected by manifest digest",
        v2_stale_b.outcome == "digest_mismatch"
        and stale_delivery is not None
        and stale_delivery["matches_manifest"] == 0
        and v2_b_old_receipt is None,
        v2_stale_b.error or "",
    )

    v2_b_rcpt = next(
        (r for r in receipts if r["version"] == "v2" and r["block_id"] == "B"), None
    )
    v2_c_rcpt = next(
        (r for r in receipts if r["version"] == "v2" and r["block_id"] == "C"), None
    )
    _check(
        checks,
        "v2/B reprocessed from corrected new content",
        v2_b.outcome == "processed"
        and v2_b.digest == data.DIGEST_B_V2
        and v2_b_rcpt is not None
        and v2_b_rcpt["row_keys"] == ["B-001", "B-002", "B-003"],
        json.dumps(v2_b_rcpt["row_keys"] if v2_b_rcpt else None, ensure_ascii=False),
    )
    _check(
        checks,
        "v2/C reprocessed after correction",
        v2_c.outcome == "processed"
        and v2_c.digest == data.DIGEST_C_V2
        and v2_c_rcpt is not None
        and v2_c_rcpt["row_keys"] == ["C-001", "C-002"],
    )

    _check(
        checks,
        "same path hosts two distinct versions",
        {v["version"] for v in audit["versions"]} == {"v1", "v2"},
    )

    _check(
        checks,
        "version pointer switches to v2 only at quorum",
        audit["published_version"] == "v2"
        and v2_c.publish is not None
        and v2_c.publish["to_version"] == "v2",
        audit["published_version"],
    )

    pub_event = audit["publish_events"][-1] if audit["publish_events"] else None
    change_categories = (
        {c["item_key"]: c["category"] for c in pub_event["changes"]}
        if pub_event
        else {}
    )
    _check(
        checks,
        "publish changes distinguish reused A from reprocessed B/C",
        change_categories.get("A-001") == "carried_reused"
        and change_categories.get("A-002") == "carried_reused"
        and change_categories.get("B-001") == "reprocessed"
        and change_categories.get("B-003") == "reprocessed"
        and change_categories.get("C-002") == "reprocessed",
        json.dumps(change_categories, ensure_ascii=False),
    )

    live = {row["sku"]: row for row in audit["published_items"]}
    _check(
        checks,
        "published view serves v2 new B and fixed C",
        live.get("B-001", {}).get("name") == "伺服电机（新款）"
        and abs(live.get("B-001", {}).get("price", 0) - 1399.0) < 1e-9
        and "B-003" in live
        and abs(live.get("C-002", {}).get("price", 0) - 188.0) < 1e-9
        and live.get("A-001", {}).get("reused") == 1,
        json.dumps(live, ensure_ascii=False, default=str),
    )

    v1_view = imp2.view_version(data.FILE_ID, "v1")
    v1_rows = {row["item_key"]: row for row in v1_view["rows"]}
    _check(
        checks,
        "v1 edition remains viewable after v2 switch with old B content",
        v1_rows.get("B-001", {}).get("name") == "伺服电机（旧款）"
        and abs(v1_rows.get("B-001", {}).get("price", 0) - 1280.0) < 1e-9
        and "C-002" not in v1_rows
        and any(p["block_id"] == "C" for p in v1_view["pending"]),
        json.dumps(v1_rows, ensure_ascii=False, default=str),
    )

    _check(
        checks,
        "audit trail has exactly 5 receipts (v1 A/B + v2 A/B/C)",
        len(receipts) == 5,
        f"receipts={len(receipts)}",
    )

    return Phase2Outcome(
        paths=paths,
        recovery=recovery.to_dict(),
        redo_results=redo_results,
        v2_results={
            "A": v2_a.to_dict(),
            "B_stale": v2_stale_b.to_dict(),
            "B": v2_b.to_dict(),
            "C": v2_c.to_dict(),
        },
        audit=audit,
        checks=checks,
        passed=all(check["ok"] for check in checks),
        importer=imp2,
    )


def run_phase1_in_process(paths: NarrativePaths) -> tuple[bool, str | None, Any, Any]:
    """Run v1 A then B with a hook that loses B's ack after its commit."""

    def crash_after_b(result: Any) -> None:
        if (
            result.file_id == data.FILE_ID
            and result.version == "v1"
            and result.block_id == "B"
        ):
            raise OuterAckLost(
                "outer layer exited before receiving B's success acknowledgement"
            )

    imp1 = SupplierBatchImporter(
        paths.db_path, paths.archive_dir, crash_after_commit=crash_after_b
    )
    imp1.register_file(paths.incoming_path)
    result_a = imp1.process_block(
        data.FILE_ID, "v1", "A", rows=data.A_ROWS, digest=data.DIGEST_A
    )
    crash_caught = False
    crash_error: str | None = None
    try:
        imp1.process_block(
            data.FILE_ID, "v1", "B", rows=data.B_V1_ROWS, digest=data.DIGEST_B_V1
        )
    except OuterAckLost as exc:
        crash_caught = True
        crash_error = str(exc)
    imp1.close()
    return crash_caught, crash_error, result_a, None


def run_narrative(workdir: str | Path) -> NarrativeResult:
    paths = prepare_workdir(workdir)
    checks: list[dict[str, Any]] = []
    crash_caught, crash_error, result_a, _ = run_phase1_in_process(paths)

    _check(
        checks,
        "v1/A processed before crash",
        result_a.outcome == "processed",
        result_a.outcome,
    )
    _check(
        checks,
        "B ack loss simulated after durable commit",
        crash_caught,
        crash_error or "",
    )
    _check(
        checks,
        "v1 original file preserved for redo",
        paths.v1_archive_path.exists(),
        str(paths.v1_archive_path),
    )

    # The supplier replaces the file at the same path with v2 during downtime.
    data.write_v2_bundle(paths.incoming_path)

    phase2 = run_phase2(paths)
    checks.extend(phase2.checks)
    return NarrativeResult(
        paths=paths,
        crash_caught=crash_caught,
        crash_error=crash_error,
        phase2=phase2,
        checks=checks,
        passed=all(check["ok"] for check in checks),
    )


def render_audit_text(
    *,
    audit: dict[str, Any],
    checks: list[dict[str, Any]],
    crash_caught: bool,
    db_path: str | Path,
    archive_dir: str | Path,
) -> str:
    """Render a Chinese, human-reviewable receipt/audit report."""
    lines: list[str] = []
    add = lines.append
    add("=" * 72)
    add("供方批次导入 · 回单与复查报告 (GSB1109-PERSONAL-62849)")
    add("=" * 72)
    add(f"稳定文件编号 file_id = {data.FILE_ID}")
    add(f"数据库 = {db_path}")
    add(f"原文件归档目录 = {archive_dir}")
    add(
        f"崩溃模拟：{'已在 v1/B 提交后捕获外层丢失成功回执' if crash_caught else '未触发'}"
    )
    add("")
    add("一、处理回单（业务行与回执同一事务确认）")
    add("-" * 72)
    add("回单号 | 版次 | 块 | 动作 | 行数 | 来源旧回单")
    for rcpt in audit["receipts"]:
        source = rcpt.get("source_receipt_id") or "-"
        add(
            f"{rcpt['receipt_id']} | {rcpt['version']} | {rcpt['block_id']} | "
            f"{rcpt['action']} | {rcpt['row_count']} | {source}"
        )
    add("")
    add("二、旧块复用复查（哪次使用了旧块）")
    add("-" * 72)
    if audit["reuse"]:
        for entry in audit["reuse"]:
            add(
                f"  {entry['version']}/{entry['block_id']} 复用 "
                f"{entry['source_version']}/{entry['source_block_id']} "
                f"内容摘要 {str(entry['digest'])[:16]}…"
            )
            add(
                f"    新回单 {entry['receipt_id']} -> 旧回单 {entry['source_receipt_id']}"
            )
    else:
        add("  （无复用）")
    add("")
    add("三、待处理记录（保留原始值，可重做）")
    add("-" * 72)
    for pending in audit["pending"]:
        add(
            f"  [{pending['status']}] {pending['version']}/{pending['block_id']} "
            f"字段 {pending['bad_field']} 原值={pending['bad_value']!r}"
        )
        add(f"    原因：{pending['error']}")
        add(f"    原始载荷：{pending['original_payload_json'][:120]}…")
    add("")
    add("四、v2/B 临时重传旧内容的投递记录")
    add("-" * 72)
    for delivery in audit["deliveries"]:
        if delivery["version"] == "v2" and delivery["block_id"] == "B":
            add(
                f"  {delivery['created_at']} {delivery['outcome']:<18} "
                f"manifest匹配={delivery['matches_manifest']} digest={str(delivery['digest'])[:16]}"
            )
            if delivery["error"]:
                add(f"    {delivery['error']}")
    add("")
    add("五、版本切换与新版本业务变动")
    add("-" * 72)
    add(f"当前已发布版次 published_version = {audit['published_version']}")
    for event in audit["publish_events"]:
        add(
            f"  发布事件 {event['event_id']}: {event['from_version']} -> {event['to_version']}"
        )
        for change in event["changes"]:
            tag = "实际重新处理" if change["category"] == "reprocessed" else "沿用旧块"
            add(
                f"    {change['item_key']:<8} {change['change_kind']:<9} [{tag}] "
                f"回单 {change['receipt_id']}"
            )
    add("")
    add("六、发布后业务表（当前可读版）")
    add("-" * 72)
    for row in audit["published_items"]:
        flag = "（旧块沿用）" if row["reused"] else ""
        add(
            f"  {row['sku']:<8} {row['name']:<22} price={row['price']:<10} "
            f"qty={row['qty']:<4} 来自 {row['pub_version']}/{row['pub_block_id']}{flag}"
        )
    add("")
    add("七、场景验收检查")
    add("-" * 72)
    for check in checks:
        add(f"  [{'PASS' if check['ok'] else 'FAIL'}] {check['name']}")
        if not check["ok"] and check["detail"]:
            add(f"         详情：{check['detail']}")
    add("=" * 72)
    add(
        f"结论：{'全部检查通过 ✅' if all(c['ok'] for c in checks) else '存在未通过检查 ❌'}"
    )
    add("=" * 72)
    return "\n".join(lines)
