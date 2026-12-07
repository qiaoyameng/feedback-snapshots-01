import json

import pytest

from supplier_batch import (
    CatalogRowConverter,
    OuterAckLost,
    SupplierBatchImporter,
    BundleFormatError,
    digest_content,
    write_bundle,
)
from supplier_batch import scenario_data as sd
from sqlite_utils.utils import sqlite3

FILE_ID = sd.FILE_ID


def make_importer(tmp_path, name="importer.db"):
    return SupplierBatchImporter(
        tmp_path / "state" / name,
        tmp_path / "archive",
    )


def test_digest_is_canonical_and_content_sensitive():
    rows_a = [{"sku": "A-1", "price": "1", "qty": "2"}]
    rows_b = [{"qty": "2", "price": "1", "sku": "A-1"}]
    assert digest_content(rows_a) == digest_content(rows_b)
    changed = [{"sku": "A-1", "price": "2", "qty": "2"}]
    assert digest_content(rows_a) != digest_content(changed)


def test_catalog_converter_parses_numeric_strings_and_rejects_bad_value():
    converter = CatalogRowConverter()
    converted = converter.convert_rows(sd.C_V1_BAD_ROWS[:1], "C")
    assert converted[0]["price"] == 45.0
    assert converted[0]["qty"] == 10

    from supplier_batch.errors import BlockConversionError

    with pytest.raises(BlockConversionError) as exc_info:
        converter.convert_rows(sd.C_V1_BAD_ROWS, "C")
    error = exc_info.value
    assert error.field == "price"
    assert error.value == "面议"
    assert error.row_index == 1


def test_bundle_round_trip_and_tamper_detection(tmp_path):
    path = write_bundle(tmp_path / "bundle.json", FILE_ID, "v1", {"A": sd.A_ROWS})
    from supplier_batch import load_bundle

    bundle = load_bundle(path)
    assert bundle.file_id == FILE_ID
    assert bundle.version == "v1"
    assert bundle.block_order == ["A"]
    assert bundle.expected_digests["A"] == sd.DIGEST_A

    tampered = tmp_path / "tampered.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["blocks"][0]["rows"][0]["price"] = "999"
    tampered.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(BundleFormatError):
        load_bundle(tampered)


def test_processed_block_commits_rows_and_receipt_together(tmp_path):
    importer = make_importer(tmp_path)
    try:
        result = importer.process_block(
            FILE_ID, "v1", "A", rows=sd.A_ROWS, digest=sd.DIGEST_A
        )
        assert result.ok and result.outcome == "processed"
        assert result.row_count == 2 and result.receipt_id

        receipt = importer.store.receipt_by_id(result.receipt_id)
        assert receipt["action"] == "processed"
        assert json.loads(receipt["row_keys_json"]) == ["A-001", "A-002"]

        landing = importer.store.receipt_landing_rows(result.receipt_id)
        assert [row["item_key"] for row in landing] == ["A-001", "A-002"]
        assert landing[0]["name"] == "内六角螺钉 M6×20"
        assert landing[0]["price"] == pytest.approx(0.12)

        block = importer.store.get_block(FILE_ID, "v1", "A")
        assert block["status"] == "confirmed"
        assert block["last_receipt_id"] == result.receipt_id

        other = sqlite3.connect(str(tmp_path / "state" / "importer.db"))
        count = other.execute("SELECT COUNT(*) FROM sb_receipts").fetchone()[0]
        assert count == 1
        other.close()
    finally:
        importer.close()


def test_reprocessing_same_block_is_idempotent(tmp_path):
    importer = make_importer(tmp_path)
    try:
        first = importer.process_block(
            FILE_ID, "v1", "A", rows=sd.A_ROWS, digest=sd.DIGEST_A
        )
        second = importer.process_block(
            FILE_ID, "v1", "A", rows=sd.A_ROWS, digest=sd.DIGEST_A
        )
        assert first.outcome == "processed"
        assert second.outcome == "already_confirmed"
        assert second.receipt_id == first.receipt_id

        receipts = importer.receipts(FILE_ID, "v1")
        assert len(receipts) == 1
        landing = importer.store._dicts(
            "SELECT COUNT(*) AS n FROM sb_item_landing WHERE block_id = 'A'"
        )
        assert landing[0]["n"] == 2
        outcomes = [d["outcome"] for d in importer.store.deliveries(FILE_ID)]
        assert "processed" in outcomes and "already_confirmed" in outcomes
    finally:
        importer.close()


def test_failed_conversion_preserves_original_pending_record(tmp_path):
    importer = make_importer(tmp_path)
    try:
        result = importer.process_block(
            FILE_ID, "v1", "C", rows=sd.C_V1_BAD_ROWS, digest=sd.DIGEST_C_V1_BAD
        )
        assert not result.ok and result.outcome == "conversion_failed"
        assert "面议" in result.error

        pending = importer.pending_records(FILE_ID, "v1")
        assert len(pending) == 1
        record = pending[0]
        assert record["block_id"] == "C"
        assert record["bad_field"] == "price"
        assert record["bad_value"] == "面议"
        assert record["status"] == "pending"
        assert "面议" in record["original_payload_json"]

        assert importer.receipts(FILE_ID, "v1") == []
        assert (
            importer.store._dicts(
                "SELECT COUNT(*) AS n FROM sb_item_landing WHERE block_id = 'C'"
            )[0]["n"]
            == 0
        )

        blob = tmp_path / "archive" / "blobs" / f"{sd.DIGEST_C_V1_BAD}.json"
        assert blob.exists()
        assert "面议" in blob.read_text(encoding="utf-8")

        block = importer.store.get_block(FILE_ID, "v1", "C")
        assert block["status"] == "failed"
    finally:
        importer.close()


def test_failed_confirmation_rolls_back_business_rows_and_receipt(tmp_path):
    importer = make_importer(tmp_path)
    try:
        importer.store.db.execute(
            """
            CREATE TRIGGER sb_receipts_fail_before_insert
            BEFORE INSERT ON sb_receipts
            BEGIN
                SELECT raise(abort, 'receipt commit blocked by test trigger');
            END
            """
        )
        with pytest.raises(sqlite3.IntegrityError, match="receipt commit blocked"):
            importer.process_block(
                FILE_ID,
                "v9",
                "Z",
                rows=[{"sku": "Z-1", "name": "测试件", "price": "1.00", "qty": "1"}],
            )

        assert (
            importer.store.receipt_for_coordinate(
                FILE_ID,
                "v9",
                "Z",
                digest_content(
                    [{"sku": "Z-1", "name": "测试件", "price": "1.00", "qty": "1"}]
                ),
            )
            is None
        )
        assert (
            importer.store._dicts("SELECT * FROM sb_item_landing WHERE block_id = 'Z'")
            == []
        )
        block = importer.store.get_block(FILE_ID, "v9", "Z")
        assert block["status"] == "pending"
        assert block["last_receipt_id"] is None
        assert not importer.store.db.conn.in_transaction
    finally:
        importer.close()


def test_cross_version_reuse_links_new_receipt_to_source(tmp_path):
    importer = make_importer(tmp_path)
    try:
        v1_a = importer.process_block(
            FILE_ID, "v1", "A", rows=sd.A_ROWS, digest=sd.DIGEST_A
        )
        v2_a = importer.process_block(
            FILE_ID, "v2", "A", rows=sd.A_ROWS, digest=sd.DIGEST_A
        )
        assert v1_a.outcome == "processed"
        assert v2_a.outcome == "reused"
        assert v2_a.source_receipt_id == v1_a.receipt_id

        reuse = importer.reuse_audit(FILE_ID)
        assert len(reuse) == 1
        assert reuse[0]["version"] == "v2"
        assert reuse[0]["block_id"] == "A"
        assert reuse[0]["source_version"] == "v1"
        assert reuse[0]["source_block_id"] == "A"

        # Reuse writes no fresh version-scoped business landing rows.
        assert (
            importer.store._dicts(
                "SELECT COUNT(*) AS n FROM sb_item_landing WHERE version = 'v2'"
            )[0]["n"]
            == 0
        )

        view = importer.view_version(FILE_ID, "v2")
        keys = {row["item_key"] for row in view["rows"]}
        assert keys == {"A-001", "A-002"}
        assert all(row["via_reuse"] for row in view["rows"])
    finally:
        importer.close()


def test_same_path_new_version_is_a_distinct_edition(tmp_path):
    incoming = tmp_path / "incoming" / "supplier.json"
    incoming.parent.mkdir(parents=True)
    sd.write_v1_bundle(incoming, bad_c=False)
    importer = make_importer(tmp_path, name="path.db")
    try:
        importer.import_file(incoming)
        assert importer.published_version(FILE_ID) == "v1"

        # The supplier replaces the bytes at the very same path with v2.
        sd.write_v2_bundle(incoming)
        bundle_v2 = importer.register_file(incoming)
        assert bundle_v2.version == "v2"
        versions = {row["version"] for row in importer.store.list_versions(FILE_ID)}
        assert versions == {"v1", "v2"}

        # v1/B's committed receipt must not satisfy the v2/B slot.
        complete_v2, checks = importer.store.quorum_status(FILE_ID, "v2")
        assert complete_v2 is False
        b_check = next(check for check in checks if check["block_id"] == "B")
        assert b_check["confirmed"] is False
    finally:
        importer.close()


def test_published_pointer_stays_on_previous_version_until_quorum(tmp_path):
    incoming = tmp_path / "incoming" / "supplier.json"
    incoming.parent.mkdir(parents=True)
    sd.write_v1_bundle(incoming, bad_c=False)

    importer = make_importer(tmp_path, name="pointer.db")
    try:
        v1_results = importer.import_file(incoming)
        assert all(result.ok for result in v1_results)
        assert importer.published_version(FILE_ID) == "v1"
        live_v1 = {row["sku"]: row for row in importer.published_rows(FILE_ID)}
        assert live_v1["B-001"]["name"] == "伺服电机（旧款）"
        assert live_v1["A-001"]["reused"] == 0
    finally:
        importer.close()

    sd.write_v2_bundle(incoming)
    importer2 = make_importer(tmp_path, name="pointer.db")
    try:
        importer2.register_file(incoming)
        reused_a = importer2.process_block(
            FILE_ID, "v2", "A", rows=sd.A_ROWS, digest=sd.DIGEST_A
        )
        stale_b = importer2.process_block(
            FILE_ID, "v2", "B", rows=sd.B_V1_ROWS, digest=sd.DIGEST_B_V1
        )
        assert reused_a.outcome == "reused"
        assert stale_b.outcome == "digest_mismatch"

        # v2 is incomplete: the read-served edition remains v1 with old B data.
        assert importer2.published_version(FILE_ID) == "v1"
        live_mid = {row["sku"]: row for row in importer2.published_rows(FILE_ID)}
        assert live_mid["B-001"]["name"] == "伺服电机（旧款）"
        assert "B-003" not in live_mid

        new_b = importer2.process_block(
            FILE_ID, "v2", "B", rows=sd.B_V2_ROWS, digest=sd.DIGEST_B_V2
        )
        fixed_c = importer2.process_block(
            FILE_ID, "v2", "C", rows=sd.C_V2_ROWS, digest=sd.DIGEST_C_V2
        )
        assert new_b.ok and fixed_c.ok
        assert fixed_c.publish["to_version"] == "v2"
        assert importer2.published_version(FILE_ID) == "v2"

        live_v2 = {row["sku"]: row for row in importer2.published_rows(FILE_ID)}
        assert live_v2["B-001"]["name"] == "伺服电机（新款）"
        assert live_v2["B-001"]["price"] == pytest.approx(1399.0)
        assert "B-003" in live_v2
        assert live_v2["C-002"]["price"] == pytest.approx(188.0)
        assert live_v2["A-001"]["reused"] == 1
        assert live_v2["A-001"]["pub_version"] == "v2"

        events = importer2.store.publish_events(FILE_ID)
        v2_event = [event for event in events if event["to_version"] == "v2"][-1]
        changes = {
            change["item_key"]: change
            for change in importer2.store.publish_changes(v2_event["event_id"])
        }
        assert changes["A-001"]["change_kind"] == "unchanged"
        assert changes["A-001"]["category"] == "carried_reused"
        assert changes["B-001"]["change_kind"] == "update"
        assert changes["B-003"]["change_kind"] == "insert"
        assert changes["C-002"]["change_kind"] == "update"
    finally:
        importer2.close()


def test_recover_reconciles_committed_block_after_ack_loss(tmp_path):
    db_path = tmp_path / "ack" / "d.db"
    archive = tmp_path / "ack" / "archive"

    def lose_b_ack(result):
        if result.version == "v1" and result.block_id == "B":
            raise OuterAckLost("outer exited before success")

    importer = SupplierBatchImporter(db_path, archive, crash_after_commit=lose_b_ack)
    try:
        importer.process_block(FILE_ID, "v1", "A", rows=sd.A_ROWS, digest=sd.DIGEST_A)
        with pytest.raises(OuterAckLost):
            importer.process_block(
                FILE_ID, "v1", "B", rows=sd.B_V1_ROWS, digest=sd.DIGEST_B_V1
            )
        # B's commit is durable even though the ack was lost.
        assert importer.receipts(FILE_ID, "v1")[1]["block_id"] == "B"
    finally:
        importer.close()

    restarted = SupplierBatchImporter(db_path, archive)
    try:
        report = restarted.recover()
        coords = {(entry["version"], entry["block_id"]) for entry in report.confirmed}
        assert ("v1", "A") in coords and ("v1", "B") in coords
        # Recovery must not create duplicate receipts or rows.
        assert len(restarted.receipts(FILE_ID, "v1")) == 2
        assert (
            restarted.store._dicts(
                "SELECT COUNT(*) AS n FROM sb_item_landing WHERE version = 'v1'"
            )[0]["n"]
            == 4
        )
    finally:
        restarted.close()


def test_publish_switch_is_recovered_by_idempotent_redrive(tmp_path):
    incoming = tmp_path / "incoming" / "healthy.json"
    incoming.parent.mkdir(parents=True)
    sd.write_v1_bundle(incoming, bad_c=False)
    db_path = tmp_path / "pub" / "d.db"
    archive = tmp_path / "pub" / "archive"

    # First run commits every block but the switch never happens (the process
    # stops before the quorum publish step).
    first = SupplierBatchImporter(db_path, archive, auto_publish=False)
    try:
        results = first.import_file(incoming)
        assert all(result.ok for result in results)
        assert first.published_version(FILE_ID) is None
    finally:
        first.close()

    # A restarted importer re-drives the same file; idempotent redrives of
    # the already-committed blocks recover the atomic publish switch.
    restarted = SupplierBatchImporter(db_path, archive)
    try:
        results = restarted.import_file(incoming)
        assert all(result.outcome == "already_confirmed" for result in results)
        assert restarted.published_version(FILE_ID) == "v1"
        live = {row["sku"]: row for row in restarted.published_rows(FILE_ID)}
        assert live["B-001"]["name"] == "伺服电机（旧款）"
        v1_events = [
            event
            for event in restarted.store.publish_events(FILE_ID)
            if event["to_version"] == "v1"
        ]
        assert len(v1_events) == 1
    finally:
        restarted.close()
