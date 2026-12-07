"""Acceptance narrative for GSB1109-PERSONAL-62849.

Runs the exact story from the task prompt through ``run_narrative`` (in-process
crash injection plus a fresh importer for the restart) and asserts every
required outcome:

* v1 A succeeds; v1 B commits once despite the lost acknowledgement;
* v1 C keeps a pending record containing the original unconvertible value;
* the same path now carries v2 and is treated as a new edition;
* v2 reuses only A (identical digest), while new B/C are reprocessed;
* the transient old-content retransmit of v2/B is rejected;
* the published pointer switches to v2 only after the complete set confirms;
* receipts expose old-block reuse and the rows actually reprocessed for v2.
"""

from __future__ import annotations

import sqlite3

import pytest

from supplier_batch import scenario_data as sd
from supplier_batch.scenario_runner import run_narrative


def test_full_gsb1109_personal_62849_narrative(tmp_path):
    result = run_narrative(tmp_path / "narrative-work")
    try:
        failed = [check for check in result.checks if not check["ok"]]
        assert not failed, "narrative checks failed: " + repr(failed)
        assert result.passed is True
        assert result.crash_caught is True

        audit = result.audit

        # Five receipts total: v1/A, v1/B, v2/A(reused), v2/B, v2/C.
        receipts = audit["receipts"]
        assert [(r["version"], r["block_id"], r["action"]) for r in receipts] == [
            ("v1", "A", "processed"),
            ("v1", "B", "processed"),
            ("v2", "A", "reused"),
            ("v2", "B", "processed"),
            ("v2", "C", "processed"),
        ]

        # v1 A and B each landed exactly once in the business landing table.
        conn = sqlite3.connect(str(result.paths.db_path))
        try:
            v1_landing = conn.execute(
                """
                SELECT block_id, COUNT(*) FROM sb_item_landing
                WHERE file_id = ? AND version = 'v1'
                GROUP BY block_id ORDER BY block_id
                """,
                (sd.FILE_ID,),
            ).fetchall()
            assert v1_landing == [("A", 2), ("B", 2)]
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM sb_receipts WHERE version = 'v1' AND block_id = 'B'"
                ).fetchone()[0]
                == 1
            )

            # The pending C record retains the original bad value verbatim.
            pending = conn.execute(
                """
                SELECT bad_field, bad_value, status, original_payload_json
                FROM sb_pending_records
                WHERE file_id = ? AND version = 'v1' AND block_id = 'C'
                """,
                (sd.FILE_ID,),
            ).fetchall()
            assert len(pending) == 1
            bad_field, bad_value, status, payload = pending[0]
            assert bad_field == "price"
            assert bad_value == "面议"
            assert status == "pending"
            assert "面议" in payload
        finally:
            conn.close()

        # Recovery reconciled the two durable v1 commits.
        confirmed_coords = {
            (entry["version"], entry["block_id"])
            for entry in result.recovery["confirmed"]
        }
        assert ("v1", "A") in confirmed_coords
        assert ("v1", "B") in confirmed_coords

        # Reuse audit: exactly one old-block use, v2/A <- v1/A.
        reuse = audit["reuse"]
        assert len(reuse) == 1
        assert reuse[0]["version"] == "v2"
        assert reuse[0]["block_id"] == "A"
        assert reuse[0]["source_version"] == "v1"
        assert reuse[0]["source_block_id"] == "A"
        v1_a_receipt = next(
            r for r in receipts if r["version"] == "v1" and r["block_id"] == "A"
        )
        assert reuse[0]["source_receipt_id"] == v1_a_receipt["receipt_id"]

        # The stale v2/B old-content retransmit is a mismatch delivery with no receipt.
        v2_b_deliveries = [
            d
            for d in audit["deliveries"]
            if d["version"] == "v2" and d["block_id"] == "B"
        ]
        outcomes = [(d["outcome"], d["matches_manifest"]) for d in v2_b_deliveries]
        assert ("digest_mismatch", 0) in outcomes
        assert ("processed", 1) in outcomes
        assert not [
            r
            for r in receipts
            if r["version"] == "v2"
            and r["block_id"] == "B"
            and r["digest"] == sd.DIGEST_B_V1
        ]

        # New-version reprocessing covers exactly B's three keys and C's two;
        # A's keys are carried via reuse and are not reprocessed.
        v2_b = next(
            r for r in receipts if r["version"] == "v2" and r["block_id"] == "B"
        )
        v2_c = next(
            r for r in receipts if r["version"] == "v2" and r["block_id"] == "C"
        )
        assert v2_b["row_keys"] == ["B-001", "B-002", "B-003"]
        assert v2_c["row_keys"] == ["C-001", "C-002"]

        # Switch happened only at quorum and the changeset classifies rows.
        assert audit["published_version"] == "v2"
        event = audit["publish_events"][-1]
        changes = {c["item_key"]: c for c in event["changes"]}
        assert changes["A-001"]["category"] == "carried_reused"
        assert changes["B-001"]["category"] == "reprocessed"
        assert changes["B-003"]["category"] == "reprocessed"
        assert changes["C-002"]["category"] == "reprocessed"

        live = {row["sku"]: row for row in audit["published_items"]}
        assert live["B-001"]["name"] == "伺服电机（新款）"
        assert live["B-001"]["price"] == pytest.approx(1399.0)
        assert live["C-002"]["price"] == pytest.approx(188.0)
        assert live["A-001"]["reused"] == 1

        # The old v1 edition is still inspectable with its old B content.
        v1_view = result.phase2.importer.view_version(sd.FILE_ID, "v1")
        v1_rows = {row["item_key"]: row for row in v1_view["rows"]}
        assert v1_rows["B-001"]["name"] == "伺服电机（旧款）"
        assert v1_rows["B-001"]["price"] == pytest.approx(1280.0)
        assert any(p["block_id"] == "C" for p in v1_view["pending"])

        # The preserved original v1 file is redoable on disk.
        assert result.paths.v1_archive_path.exists()
        assert "面议" in result.paths.v1_archive_path.read_text(encoding="utf-8")
    finally:
        result.close()
