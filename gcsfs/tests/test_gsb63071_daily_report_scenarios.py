"""Scenario tests for the GCS daily business-time registration/reconciliation.

These tests encode the handover receipt, stale directory-cache, generation /
metageneration versioning, immutable daily accounts, revocation and parallel
reconciliation rules described for GSB1109-PERSONAL-63071.  The domain tests
use a scriptable in-memory metadata reader with an explicit call log; the two
filesystem tests exercise the real ``GCSFileSystem.info`` /
``read_object_metadata`` cache-bypass paths with ``_call`` mocked.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from gcsfs.core import GCSFileSystem
from gcsfs.daily_report import (
    CONFIRMED,
    PENDING,
    AccountNotFoundError,
    DailyReport,
    DuplicateReceiptError,
    GCSFSInfoReader,
    HandoverWindow,
    InMemoryObjectReader,
    ReceiptNotFoundError,
    ReconciliationNotice,
    business_date_of,
)

CST = timezone(timedelta(hours=8))

R_M1_BT = "2026-01-31T23:50:00+08:00"
R_M2_BT = "2026-02-01T00:10:00+08:00"
R_M3_BT = "2026-02-03T09:00:00+08:00"
R_M1_UPDATED = "2026-01-31T15:51:00.000Z"
R_M2_UPDATED = "2026-01-31T16:12:00.000Z"
R_M3_UPDATED = "2026-02-03T01:05:00.000Z"

S_G1_BT = "2026-01-20T09:00:00+08:00"
S_G1_FIXED_BT = "2026-01-20T10:30:00+08:00"
S_G1_UPDATED = "2026-01-20T01:05:00.000Z"
S_G2_UPDATED = "2026-02-02T02:30:00.000Z"


def object_info(
    name, generation, metageneration, *, business_time=None, updated=None, metadata=None
):
    meta = dict(metadata or {})
    if business_time is not None:
        meta["business_time"] = business_time
    info = {
        "name": name,
        "type": "file",
        "size": 17,
        "generation": generation,
        "metageneration": metageneration,
        "metadata": meta,
    }
    if updated is not None:
        info["updated"] = updated
    return info


def r_m1_info():
    return object_info("R", "g1", "m1", business_time=R_M1_BT, updated=R_M1_UPDATED)


def r_m2_info():
    return object_info("R", "g1", "m2", business_time=R_M2_BT, updated=R_M2_UPDATED)


def r_m3_info():
    return object_info("R", "g1", "m3", business_time=R_M3_BT, updated=R_M3_UPDATED)


class TestBusinessDate:
    def test_business_day_follows_declared_offset_not_utc(self):
        assert business_date_of(R_M1_BT) == "2026-01-31"
        assert business_date_of(R_M2_BT) == "2026-02-01"
        assert business_date_of(R_M3_BT) == "2026-02-03"

    def test_actual_storage_clock_is_independent(self):
        from gcsfs.daily_report import parse_timestamp

        actual = parse_timestamp(R_M2_UPDATED)
        assert actual is not None
        assert actual.date().isoformat() == "2026-01-31"
        assert business_date_of(R_M2_BT) == "2026-02-01"


class TestHandoverWindow:
    def test_receipt_numbers_unique_and_record_full_payload(self):
        window = HandoverWindow(window_id="shift-a")
        first = window.receive(
            ReconciliationNotice(
                name="R",
                generation="g1",
                metageneration="m1",
                business_time=R_M1_BT,
                metadata={"business_time": R_M1_BT},
                updated=R_M1_UPDATED,
                source="us-central1",
                notice_id="n-1",
                received_at=datetime(2026, 1, 31, 15, 52, tzinfo=timezone.utc),
            )
        )
        second = window.receive(
            name="R",
            generation="g1",
            metageneration="m2",
            business_time=R_M2_BT,
            source="asia-east1",
        )

        assert first.receipt_id != second.receipt_id
        assert first.receipt_id == "RCV-000001"
        assert second.receipt_id == "RCV-000002"
        assert first.name == "R"
        assert first.generation == "g1"
        assert first.metageneration == "m1"
        assert first.raw_metadata["business_time"] == R_M1_BT
        assert first.updated == R_M1_UPDATED
        assert first.source == "us-central1"
        assert first.received_at == datetime(2026, 1, 31, 15, 52, tzinfo=timezone.utc)

        with pytest.raises(DuplicateReceiptError):
            window.receive(name="R", generation="g1", receipt_id=first.receipt_id)
        with pytest.raises(ReceiptNotFoundError):
            window.get("RCV-999999")

    def test_revoke_references_exactly_one_receipt(self):
        window = HandoverWindow()
        receipt = window.receive(name="R", generation="g1", metageneration="m2")
        other = window.receive(name="R", generation="g1", metageneration="m1")

        revocation = window.revoke(
            receipt.receipt_id, actor="supervisor", reason="wrong business time"
        )
        assert revocation.receipt_id == receipt.receipt_id
        assert receipt.revoked is True
        assert other.revoked is False
        assert window.query(revoked=True) == [receipt]
        assert window.query(revoked=False) == [other]


class TestRCorrectionLifecycle:
    def test_m1_account_frozen_m2_moves_day_late_m1_does_not_rollback(self):
        reader = InMemoryObjectReader({"R": r_m1_info()})
        report = DailyReport(reader=reader)

        m1 = report.receive(
            ReconciliationNotice(
                name="R",
                generation="g1",
                metageneration="m1",
                business_time=R_M1_BT,
                metadata={"business_time": R_M1_BT},
                updated=R_M1_UPDATED,
                source="us-central1",
            )
        )
        proof_m1 = report.info(m1)
        assert proof_m1["status"] == CONFIRMED
        assert proof_m1["provenance"] == "live"
        assert proof_m1["name"] == "R"
        assert proof_m1["generation"] == "g1"
        assert proof_m1["metageneration"] == "m1"
        assert proof_m1["metadata"]["business_time"] == R_M1_BT
        assert proof_m1["business_date"] == "2026-01-31"
        assert proof_m1["actual_modified_at"] == R_M1_UPDATED
        assert proof_m1["receipt_id"] == m1.receipt_id
        assert reader.read_count == 1
        assert reader.calls == [("R", "g1", "m1")]

        jan31_account = report.publish("2026-01-31")
        jan_row = jan31_account.entry_for("R")
        assert jan_row is not None
        assert jan_row.status == CONFIRMED
        assert jan_row.business_date == "2026-01-31"
        assert jan_row.business_time == R_M1_BT
        assert jan_row.actual_modified_at == R_M1_UPDATED

        # Service now holds the corrected m2 for the same content generation.
        reader.set_object("R", r_m2_info())
        m2 = report.receive(
            ReconciliationNotice(
                name="R",
                generation="g1",
                metageneration="m2",
                business_time=R_M2_BT,
                metadata={"business_time": R_M2_BT},
                updated=R_M2_UPDATED,
                source="us-central1",
            )
        )
        proof_m2 = report.info(m2)
        assert proof_m2["status"] == CONFIRMED
        assert proof_m2["metageneration"] == "m2"
        assert proof_m2["metadata"]["business_time"] == R_M2_BT
        assert proof_m2["business_date"] == "2026-02-01"
        assert reader.read_count == 2

        current = report.current_rows()
        assert len(current) == 1
        assert current[0].metageneration == "m2"
        assert current[0].business_date == "2026-02-01"

        view = report.daily_view()
        assert [row["business_time"] for row in view["by_date"]["2026-02-01"]] == [
            R_M2_BT
        ]
        assert "2026-01-31" not in view["by_date"]

        # A late/duplicate m1 notification arrives after m2.  Its own check
        # is answered from the stored old receipt because the live read only
        # exposes m2, but the current latest must not move back.
        late_m1 = report.receive(
            ReconciliationNotice(
                name="R",
                generation="g1",
                metageneration="m1",
                business_time=R_M1_BT,
                metadata={"business_time": R_M1_BT},
                updated=R_M1_UPDATED,
                notice_id="late-m1-delivery",
            )
        )
        late_proof = report.info(late_m1)
        assert late_proof["status"] == CONFIRMED
        assert late_proof["provenance"] == "receipt"
        assert late_proof["metageneration"] == "m1"
        assert late_proof["metadata"]["business_time"] == R_M1_BT

        old_m1_proof = report.info(m1)
        assert old_m1_proof["status"] == CONFIRMED
        assert old_m1_proof["provenance"] == "receipt"
        assert old_m1_proof["receipt_id"] == m1.receipt_id

        assert report.current_rows()[0].metageneration == "m2"
        latest_feb = report.publish("2026-02-01")
        assert latest_feb.entry_for("R").business_time == R_M2_BT

        # Reopening the account published at m1 completion still proves m1.
        reopened_jan = report.reopen("2026-01-31")
        assert reopened_jan.account_id == jan31_account.account_id
        assert reopened_jan.entry_for("R").business_time == R_M1_BT
        assert reopened_jan.entry_for("R").metageneration == "m1"
        assert report.reopen("2026-01-31", revision=1).entry_for("R").receipt_id == (
            m1.receipt_id
        )
        # The frozen snapshot is unaffected by later state changes.
        assert jan31_account.entry_for("R").business_time == R_M1_BT

    def test_live_only_newer_version_without_old_receipt_is_pending(self):
        reader = InMemoryObjectReader({"R": r_m3_info()})
        report = DailyReport(reader=reader)

        result = report.info(
            name="R",
            generation="g1",
            metageneration="m9",
            business_time="2026-02-09T00:00:00+08:00",
        )
        assert result["status"] == PENDING
        assert result["pending"] is True
        assert result["info"] is None
        assert result["reasons"]
        assert reader.read_count == 1


class TestSGenerationReplacement:
    def test_new_generation_without_supplier_time_is_pending_history_keeps_g1(self):
        reader = InMemoryObjectReader(
            {
                "S": object_info(
                    "S", "g1", "m1", business_time=S_G1_BT, updated=S_G1_UPDATED
                )
            }
        )
        report = DailyReport(reader=reader)

        s_g1 = report.receive(
            ReconciliationNotice(
                name="S",
                generation="g1",
                metageneration="m1",
                business_time=S_G1_BT,
                metadata={"business_time": S_G1_BT},
                updated=S_G1_UPDATED,
                source="region-a",
            )
        )
        proof = report.info(s_g1)
        assert proof["status"] == CONFIRMED
        report.publish("2026-01-20")

        # Same name is now served by content generation g2; the supplier never
        # provided business_time for g2, only the real storage clock exists.
        s_g2_info = object_info("S", "g2", "m1", metadata={}, updated=S_G2_UPDATED)
        reader.set_object("S", s_g2_info)
        reader.set_generation("S", "g2", s_g2_info)
        s_g2 = report.receive(
            ReconciliationNotice(
                name="S",
                generation="g2",
                metageneration="m1",
                metadata={},
                updated=S_G2_UPDATED,
                source="region-b",
            )
        )
        g2_proof = report.info(s_g2)
        assert g2_proof["status"] == CONFIRMED
        assert g2_proof["generation"] == "g2"
        assert g2_proof["business_time"] is None

        rows = report.current_rows()
        assert len(rows) == 1
        s_row = rows[0]
        assert s_row.name == "S"
        assert s_row.generation == "g2"
        assert s_row.status == PENDING
        assert s_row.reason == "business_time_not_provided"
        assert s_row.business_time is None
        assert s_row.business_date is None
        assert s_row.actual_modified_at == S_G2_UPDATED
        assert s_row.receipt_id == s_g2.receipt_id
        assert report.pending_objects()[0].generation == "g2"

        history = report.history("S")
        g1_records = [r for r in history if r.generation == "g1"]
        assert len(g1_records) == 1
        assert g1_records[0].business_time == S_G1_BT

        # A late correction to old generation g1 must not supply g2's time.
        s_g1_fixed_info = object_info(
            "S", "g1", "m2", business_time=S_G1_FIXED_BT, updated=S_G1_UPDATED
        )
        reader.set_generation("S", "g1", s_g1_fixed_info)
        late_g1_fix = report.receive(
            ReconciliationNotice(
                name="S",
                generation="g1",
                metageneration="m2",
                business_time=S_G1_FIXED_BT,
                metadata={"business_time": S_G1_FIXED_BT},
                updated=S_G1_UPDATED,
            )
        )
        fix_proof = report.info(late_g1_fix)
        assert fix_proof["status"] == CONFIRMED
        assert fix_proof["metageneration"] == "m2"

        s_row = report.current_rows()[0]
        assert s_row.generation == "g2"
        assert s_row.status == PENDING
        assert s_row.business_time is None
        assert s_row.receipt_id == s_g2.receipt_id

        ordered = report.history("S")
        assert [(r.generation, r.metageneration) for r in ordered] == [
            ("g1", "m1"),
            ("g1", "m2"),
            ("g2", "m1"),
        ]
        g1_latest = report.history("S")[1]
        assert g1_latest.business_time == S_G1_FIXED_BT


class TestRevocationAndM3:
    def test_revoke_m2_holds_r_g1_pending_m1_openable_m3_targeted_refresh(self):
        reader = InMemoryObjectReader({"R": r_m1_info()})
        report = DailyReport(reader=reader)

        m1 = report.receive(
            ReconciliationNotice(
                name="R",
                generation="g1",
                metageneration="m1",
                business_time=R_M1_BT,
                metadata={"business_time": R_M1_BT},
                updated=R_M1_UPDATED,
            )
        )
        report.info(m1)
        jan_account = report.publish("2026-01-31")

        reader.set_object("R", r_m2_info())
        m2 = report.receive(
            ReconciliationNotice(
                name="R",
                generation="g1",
                metageneration="m2",
                business_time=R_M2_BT,
                metadata={"business_time": R_M2_BT},
                updated=R_M2_UPDATED,
            )
        )
        report.info(m2)
        feb_account_v1 = report.publish("2026-02-01", actor="day-clerk")
        assert feb_account_v1.entry_for("R").business_time == R_M2_BT

        # An unrelated object/date must remain outside R's targeted refresh.
        other = report.receive(
            ReconciliationNotice(
                name="T",
                generation="g1",
                metageneration="m1",
                business_time="2026-01-15T08:00:00+08:00",
                metadata={"business_time": "2026-01-15T08:00:00+08:00"},
                updated="2026-01-15T00:00:00.000Z",
                source="region-c",
            )
        )
        report.info(other)
        report.publish("2026-01-15")

        # Month-end supervisor approves revocation of the one wrong receipt.
        revocation = report.revoke(
            m2.receipt_id,
            actor="shift-supervisor",
            reason="supplier correction erroneous",
        )
        assert revocation.receipt_id == m2.receipt_id
        assert m2.revoked is True
        assert report.withdrawals(name="R")[0].receipt_id == m2.receipt_id

        feb_revoked = report.publish("2026-02-01", actor="shift-supervisor")
        r_row = feb_revoked.entry_for("R")
        assert r_row.status == PENDING
        assert r_row.generation == "g1"
        assert r_row.reason == "active_receipt_revoked_without_replacement"

        # The published Feb revision from before revocation stays provable.
        assert report.reopen("2026-02-01", revision=1).entry_for("R").business_time == (
            R_M2_BT
        )
        assert report.reopen("2026-02-01").account_id == feb_revoked.account_id

        # Old m1 remains openable as history but is not reinstated as latest.
        assert report.window.get(m1.receipt_id).business_time == R_M1_BT
        assert report.history("R")[0].receipt_id == m1.receipt_id
        assert report.current_rows()[0].status == PENDING
        assert report.current_rows()[0].receipt_id == m2.receipt_id

        with pytest.raises(ReceiptNotFoundError):
            report.revoke("RCV-000999", actor="supervisor")

        # m3 confirms a new time for the same generation; only R's dates move.
        reader.set_object("R", r_m3_info())
        m3 = report.receive(
            ReconciliationNotice(
                name="R",
                generation="g1",
                metageneration="m3",
                business_time=R_M3_BT,
                metadata={"business_time": R_M3_BT},
                updated=R_M3_UPDATED,
            )
        )
        m3_proof = report.info(m3)
        assert m3_proof["status"] == CONFIRMED
        assert report.current_rows()[0].metageneration == "m3"
        assert report.current_rows()[0].business_date == "2026-02-03"

        refresh = report.refresh("R")
        assert refresh.names == ("R",)
        assert refresh.affected_dates["R"] == (
            "2026-01-31",
            "2026-02-01",
            "2026-02-03",
        )
        assert refresh.metadata_reads == 0

        reads_before = reader.read_count
        recheck = report.refresh("R", recheck=True)
        assert recheck.metadata_reads == 1
        assert reader.read_count == reads_before + 1

        feb3_account = report.publish("2026-02-03")
        assert feb3_account.entry_for("R").business_time == R_M3_BT

        # Refreshing the affected Feb date yields a new revision without
        # rewriting the frozen January m1 account.
        feb_refreshed = report.publish("2026-02-01", note="after m3")
        assert report.reopen("2026-01-31").account_id == jan_account.account_id
        assert report.reopen("2026-01-31").entry_for("R").business_time == R_M1_BT
        assert feb_refreshed.entry_for("R") is None or (
            feb_refreshed.entry_for("R").status != CONFIRMED
        )

        # The unrelated January 15 account/object is untouched.
        t_account = report.reopen("2026-01-15")
        assert t_account.entry_for("T").business_time == ("2026-01-15T08:00:00+08:00")


class TestMultiRegionQueries:
    def test_updates_by_source_and_generation_read_from_receipts(self):
        report = DailyReport()
        report.receive(
            name="R",
            generation="g1",
            metageneration="m1",
            source="us-central1",
            business_time=R_M1_BT,
            metadata={"business_time": R_M1_BT},
        )
        report.receive(
            name="R",
            generation="g2",
            metageneration="m1",
            source="europe-west1",
            metadata={},
        )
        asia = report.receive(
            name="R",
            generation="g1",
            metageneration="m2",
            source="asia-east1",
            business_time=R_M2_BT,
            metadata={"business_time": R_M2_BT},
        )

        assert report.sources() == ["asia-east1", "europe-west1", "us-central1"]
        europe = report.receipts(source="europe-west1")
        assert len(europe) == 1 and europe[0].generation == "g2"
        assert len(report.receipts(name="R", generation="g1")) == 2
        assert [(r.source, r.metageneration) for r in report.updates(name="R")] == [
            ("us-central1", "m1"),
            ("europe-west1", "m1"),
            ("asia-east1", "m2"),
        ]

        report.revoke(asia.receipt_id, actor="supervisor")
        assert [r.receipt_id for r in report.withdrawals()] == [asia.receipt_id]
        assert len(report.updates(name="R")) == 2
        assert len(report.history("R")) == 3


class TestParallelReconcilers:
    def test_parallel_parties_confirm_only_their_own_target_version(self):
        # The live field only offers the newest metageneration m3.
        reader = InMemoryObjectReader({"R": r_m3_info()})
        report = DailyReport(reader=reader)

        m1 = report.receive(
            ReconciliationNotice(
                name="R",
                generation="g1",
                metageneration="m1",
                business_time=R_M1_BT,
                metadata={"business_time": R_M1_BT},
            )
        )
        m2 = report.receive(
            ReconciliationNotice(
                name="R",
                generation="g1",
                metageneration="m2",
                business_time=R_M2_BT,
                metadata={"business_time": R_M2_BT},
            )
        )

        with ThreadPoolExecutor(max_workers=2) as pool:
            future_m1 = pool.submit(report.info, m1)
            future_m2 = pool.submit(report.info, m2)
            result_m1 = future_m1.result(timeout=10)
            result_m2 = future_m2.result(timeout=10)

        assert result_m1["status"] == CONFIRMED
        assert result_m1["provenance"] == "receipt"
        assert result_m1["metageneration"] == "m1"
        assert result_m1["metadata"]["business_time"] == R_M1_BT
        assert result_m1["receipt_id"] == m1.receipt_id

        assert result_m2["status"] == CONFIRMED
        assert result_m2["provenance"] == "receipt"
        assert result_m2["metageneration"] == "m2"
        assert result_m2["metadata"]["business_time"] == R_M2_BT
        assert result_m2["receipt_id"] == m2.receipt_id

        # Each party caused exactly one live metadata read of R.
        assert reader.read_count == 2
        assert {call[2] for call in reader.calls} == {"m1", "m2"}

        # A target version with no stored old receipt is explicitly pending.
        missing = report.info(
            name="R",
            generation="g1",
            metageneration="m7",
            business_time="2026-02-07T00:00:00+08:00",
        )
        assert missing["status"] == PENDING
        assert missing["reasons"]


class TestGCSFSInfoIntegration:
    @pytest.mark.asyncio
    async def test_read_object_metadata_is_single_cache_bypassing_get(self):
        fs = GCSFileSystem(token="anon", skip_instance_cache=True)
        calls = []

        async def fake_call(method, path, *args, json_out=False, **kwargs):
            calls.append((method, path, args, kwargs))
            return {
                "kind": "storage#object",
                "name": "R",
                "bucket": "probe-bucket",
                "generation": "1700000000000001",
                "metageneration": 2,
                "size": "12",
                "updated": R_M2_UPDATED,
                "metadata": {"business_time": R_M2_BT},
            }

        fs._call = fake_call
        info = await fs._read_object_metadata(
            "probe-bucket/R", generation="1700000000000001"
        )
        assert info["metageneration"] == 2
        assert info["generation"] == "1700000000000001"
        assert info["metadata"]["business_time"] == R_M2_BT
        assert len(calls) == 1
        method, path, args, kwargs = calls[0]
        assert method == "GET"
        assert path == "b/{}/o/{}"
        assert args == ("probe-bucket", "R")
        assert kwargs["generation"] == "1700000000000001"

    @pytest.mark.asyncio
    async def test_info_metageneration_pin_bypasses_stale_parent_cache(self):
        fs = GCSFileSystem(token="anon", skip_instance_cache=True)
        stale_r = object_info(
            "probe-bucket/R",
            "1700000000000001",
            1,
            business_time=R_M1_BT,
            updated=R_M1_UPDATED,
        )
        other_t = object_info(
            "probe-bucket/T",
            "1700000000000002",
            1,
            business_time="2026-01-01T00:00:00+08:00",
            updated="2026-01-01T00:00:00.000Z",
        )
        fs.dircache["probe-bucket"] = [stale_r, other_t]

        async def fake_call(method, path, *args, json_out=False, **kwargs):
            if "/o" in path:
                return {
                    "kind": "storage#object",
                    "name": "R",
                    "bucket": "probe-bucket",
                    "generation": "1700000000000001",
                    "metageneration": 2,
                    "size": "12",
                    "updated": R_M2_UPDATED,
                    "metadata": {"business_time": R_M2_BT},
                }
            return {"items": []}

        fs._call = fake_call
        fresh = await fs._info(
            "probe-bucket/R",
            generation="1700000000000001",
            metageneration=2,
        )
        assert fresh["metageneration"] == 2
        assert fresh["metadata"]["business_time"] == R_M2_BT

        # The cached sibling directory result remains available and untouched.
        cached = fs.dircache["probe-bucket"]
        assert {entry["name"] for entry in cached} == {
            "probe-bucket/R",
            "probe-bucket/T",
        }
        assert cached[0]["metageneration"] == 1

    def test_gcsfs_reader_adapter_counts_one_fresh_read(self):
        class FakeFS:
            def __init__(self):
                self.calls = 0

            def read_object_metadata(self, path, generation=None):
                self.calls += 1
                return r_m2_info()

        reader = GCSFSInfoReader(FakeFS())
        report = DailyReport(reader=reader)
        receipt = report.receive(
            ReconciliationNotice(
                name="R",
                generation="g1",
                metageneration="m2",
                business_time=R_M2_BT,
                metadata={"business_time": R_M2_BT},
            )
        )
        result = report.info(receipt)
        assert result["status"] == CONFIRMED
        assert result["provenance"] == "live"
        assert reader.read_count == 1
        assert reader.fs.calls == 1


class TestAccountReopenErrors:
    def test_reopen_missing_account_raises(self):
        report = DailyReport()
        with pytest.raises(AccountNotFoundError):
            report.reopen("2026-01-31")
