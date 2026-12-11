"""Executable specification for GSB1109-PERSONAL-63112.

The tests below mirror every clause of the migration narrative:

* legacy messages attribute positions by body ``warehouse``/``bin``;
* header-only modern messages read B/4 on the new exit and are projected into
  the old body contract (``warehouse=B, bin=4``);
* a body A/3 against signed header B/4 is a pending same-number conflict with
  both declarations queryable and no formal allocation on either subscription;
* approval E-12 revision 2 spans B/4-6 and D/2-3 as a complete extended
  allocation; the new exit receives the formal item while the old exit only
  gets an undeliverable receipt plus the original number;
* state (including conflict receipts and delivery acknowledgements) survives
  restart and the old subscription redelivers its queued receipt + B/4 after
  reconnect without a duplicate E-12 warehousing on the new subscription;
* equivalent same-issue cross-generation re-delivery yields one warehouse
  receipt; different issue numbers with equal positions are delivered
  separately; same issue with different positions keeps the confirmed
  original and leaves the later item pending;
* conflict bursts never become formal allocations while another warehouse's
  normal message is confirmable on both generations.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from position_migration import (
    ConflictRecord,
    Delivery,
    ExtendedAllocation,
    MigrationGateway,
    Position,
    WarehouseReceipt,
    allocations_equivalent,
    run_narrative,
)
from position_migration.messages import (
    mixed_conflict_envelope,
    modern_header_envelope,
    extended_envelope,
    legacy_envelope,
)
from position_migration.scenario import (
    BURST_ISSUE,
    CF_ISSUE,
    E12_ISSUE,
    MISMATCH_ISSUE,
    OTHER_WAREHOUSE_ISSUE,
)


@pytest.fixture
def gateway():
    return MigrationGateway()


class test_PositionValueObjects:
    def test_parse_plain_position_text(self):
        assert Position.parse("B/4") == Position(warehouse="b", bin=4)
        assert str(Position.parse("a / 03")) == "A/3"

    def test_parse_position_mapping_and_tuple(self):
        assert Position.parse({"warehouse": "B", "bin": "4"}) is not None
        assert Position.parse(("D", 2)) == Position("D", 2)

    def test_position_equivalence_is_warehouse_and_bin_only(self):
        assert Position("B", 4).equivalent(Position("b", "4"))
        assert not Position("B", 4).equivalent(Position("B", 5))
        assert not allocations_equivalent(Position("B", 4), ExtendedAllocation("E-12", 2, [("B", 4, 4)]))

    def test_bin_range_inclusive(self):
        from position_migration.model import BinRange

        band = BinRange("B", 4, 6)
        assert band.bins == (4, 5, 6)
        assert band.contains_bin(5) and not band.contains_bin(7)
        assert str(BinRange("D", 2, 3)) == "D/2-3"
        assert BinRange("B", 6, 4).identity() == ("B", 4, 6)

    def test_e12_revision_two_ranges(self):
        e12 = ExtendedAllocation.parse(
            {
                "approval_no": "E-12",
                "version": "第2版",
                "segments": [
                    {"warehouse": "B", "bin_start": 4, "bin_end": 6},
                    {"warehouse": "D", "bin_start": 2, "bin_end": 3},
                ],
            }
        )
        assert e12.approval_no == "E-12"
        assert e12.version == 2
        assert [segment.identity() for segment in e12.segments] == [("B", 4, 6), ("D", 2, 3)]
        assert e12.all_positions() == (
            Position("B", 4), Position("B", 5), Position("B", 6),
            Position("D", 2), Position("D", 3),
        )

    def test_extended_equivalence_ignores_segment_order_and_shape(self):
        first = ExtendedAllocation("E-12", 2, [("B", 4, 6), ("D", 2, 3)])
        second = ExtendedAllocation("e-12", "2", [("D", 2, 3), ("B", 4, 6)])
        assert first.equivalent(second)
        assert not first.equivalent(ExtendedAllocation("E-12", 1, [("B", 4, 6), ("D", 2, 3)]))
        assert not first.equivalent(ExtendedAllocation("E-12", 2, [("B", 4, 5), ("D", 2, 3)]))


class test_AttributionAndProjection:
    def test_legal_legacy_message_attributed_by_body(self, gateway):
        result = gateway.receive(legacy_envelope("I-LEG", "A", 3, message_id="M-LEG"))
        assert result.outcome == "confirmed"
        assert isinstance(result.canonical, Position)
        assert str(result.canonical) == "A/3"
        old_delivery = gateway.old.for_issue("I-LEG")[0]
        new_delivery = gateway.new.for_issue("I-LEG")[0]
        assert old_delivery.kind == "allocation"
        assert old_delivery.outgoing["body"]["warehouse"] == "A"
        assert old_delivery.outgoing["body"]["bin"] == 3
        assert new_delivery.outgoing["headers"]["warehouse"] == "A"
        assert new_delivery.outgoing["headers"]["bin"] == 3

    def test_header_only_modern_b4_new_reads_header_old_gets_body_contract(self, gateway):
        result = gateway.receive(modern_header_envelope("I-NEW", "B", 4, message_id="M-NEW"))
        assert result.outcome == "confirmed"
        assert gateway.allocation_for("I-NEW") == {"kind": "position", "warehouse": "B", "bin": 4}

        new_delivery = gateway.new.for_issue("I-NEW")[0]
        old_delivery = gateway.old.for_issue("I-NEW")[0]
        assert new_delivery.kind == "allocation"
        assert (new_delivery.outgoing["headers"]["warehouse"],
                new_delivery.outgoing["headers"]["bin"]) == ("B", 4)

        assert old_delivery.kind == "compatibility"
        assert old_delivery.outgoing["format"] == "legacy_body_compat"
        assert old_delivery.outgoing["body"] == {"warehouse": "B", "bin": 4}

    def test_projection_preserves_original_envelope(self, gateway):
        gateway.receive(modern_header_envelope("I-NEW", "B", 4, message_id="M-NEW"))
        old_delivery = gateway.old.for_issue("I-NEW")[0]
        original = old_delivery.original_envelope
        assert original["message_id"] == "M-NEW"
        assert original["issue_no"] == "I-NEW"
        assert original["headers"] == {"warehouse": "B", "bin": 4}
        assert original["body"] == {}
        assert old_delivery.outgoing["body"] is not original["body"]

    def test_flat_legacy_mapping_is_treated_as_body_contract(self, gateway):
        result = gateway.receive({"message_id": "M-FLAT", "issue_no": "I-FLAT",
                                  "warehouse": "A", "bin": 3})
        assert result.outcome == "confirmed"
        assert str(result.canonical) == "A/3"
        assert gateway.old.for_issue("I-FLAT")[0].outgoing["body"]["bin"] == 3

    def test_accepts_kwargs_and_common_issue_aliases(self, gateway):
        result = gateway.receive(signing_no="S-ALIAS", message_id="M-ALIAS",
                                 headers={"warehouse": "C", "bin": 9})
        assert result.issue_no == "S-ALIAS"
        assert gateway.receipt_for_issue("S-ALIAS").message_id == "M-ALIAS"

    def test_accepts_message_like_object_with_headers_and_bytes_body(self, gateway):
        import types

        message = types.SimpleNamespace(
            message_id="M-OBJ",
            properties={"message_id": "M-OBJ", "correlation_id": "C1"},
            headers={"issue_no": "I-OBJ", "warehouse": "B", "bin": 4},
            body=json.dumps({"note": "json body"}).encode("utf-8"),
        )
        result = gateway.receive(message)
        assert result.outcome == "confirmed"
        assert result.issue_no == "I-OBJ"
        assert str(result.canonical) == "B/4"
        old_delivery = gateway.old.for_issue("I-OBJ")[0]
        assert old_delivery.outgoing["body"]["warehouse"] == "B"
        assert old_delivery.outgoing["body"]["note"] == "json body"


class test_ConflictArbitration:
    def test_mixed_body_a3_header_b4_is_pending_with_both_declarations(self, gateway):
        result = gateway.receive(mixed_conflict_envelope(
            CF_ISSUE, body_position=("A", 3), header_position=("B", 4)))
        assert result.outcome == "conflict"
        assert result.conflict is not None
        assert gateway.allocation_for(CF_ISSUE) is None
        records = gateway.conflicts(CF_ISSUE)
        assert len(records) == 1
        payload = json.dumps(records[0].declarations, ensure_ascii=False)
        assert any(
            item["source"] == "body"
            and item["declaration"] == {"kind": "position", "warehouse": "A", "bin": 3}
            for item in records[0].declarations
        )
        assert any(
            item["source"] == "headers" and item["declaration"]["warehouse"] == "B"
            and item["declaration"]["bin"] == 4
            for item in records[0].declarations
        )
        assert "A" in payload and "B" in payload

    def test_conflict_creates_no_delivery_on_either_subscription(self, gateway):
        gateway.receive(mixed_conflict_envelope(CF_ISSUE))
        assert gateway.deliveries(issue_no=CF_ISSUE) == []
        assert gateway.old.for_issue(CF_ISSUE) == []
        assert gateway.new.for_issue(CF_ISSUE) == []
        assert gateway.pending_conflicts()[0].issue_no == CF_ISSUE

    def test_conflict_burst_does_not_block_other_warehouse_normal(self, gateway):
        burst_pairs = [
            (("A", 1), ("B", 1)),
            (("A", 2), ("B", 2)),
            (("A", 3), ("B", 3)),
        ]
        for index, (body_pos, head_pos) in enumerate(burst_pairs, start=1):
            result = gateway.receive(mixed_conflict_envelope(
                BURST_ISSUE, body_position=body_pos, header_position=head_pos,
                message_id=f"M-BURST-{index}"))
            assert result.outcome == "conflict"

        normal = gateway.receive(legacy_envelope(OTHER_WAREHOUSE_ISSUE, "C", 2))
        assert normal.outcome == "confirmed"
        gateway.receive_and_confirm("old")
        gateway.receive_and_confirm("new")

        assert gateway.old.signed_messages()[-1].issue_no == OTHER_WAREHOUSE_ISSUE
        assert gateway.new.signed_messages()[-1].issue_no == OTHER_WAREHOUSE_ISSUE
        assert gateway.deliveries(issue_no=BURST_ISSUE) == []
        assert not any(d.issue_no == BURST_ISSUE and d.is_formal_allocation
                       for sub in gateway.subscriptions.values() for d in sub.deliveries)
        assert len(gateway.pending_conflicts()) == 3


class test_ExtendedE12:
    def test_new_subscription_receives_complete_formal_extended(self, gateway):
        result = gateway.receive(extended_envelope(E12_ISSUE))
        assert result.outcome == "confirmed"
        assert isinstance(result.canonical, ExtendedAllocation)
        new_delivery = gateway.new.for_issue(E12_ISSUE)[0]
        headers = new_delivery.outgoing["headers"]
        assert headers["approval_no"] == "E-12"
        assert headers["version"] == 2
        assert [(segment["warehouse"], segment["bin_start"], segment["bin_end"])
                for segment in headers["position_segments"]] == [("B", 4, 6), ("D", 2, 3)]
        assert new_delivery.allocation["kind"] == "extended"

    def test_old_subscription_only_gets_undeliverable_receipt(self, gateway):
        gateway.receive(extended_envelope(E12_ISSUE, message_id="M-E12"))
        old_deliveries = gateway.old.for_issue(E12_ISSUE)
        assert len(old_deliveries) == 1
        receipt_delivery = old_deliveries[0]
        assert receipt_delivery.kind == "undeliverable_receipt"
        payload = receipt_delivery.outgoing
        assert payload["receipt_type"] == "undeliverable"
        assert payload["original_message_id"] == "M-E12"
        assert payload["approval_no"] == "E-12"
        assert payload["version"] == 2
        assert receipt_delivery.is_formal_allocation is False
        assert gateway.undeliverable_receipts("old")[0].delivery_id == receipt_delivery.delivery_id

    def test_normal_items_still_flow_to_old_alongside_e12(self, gateway):
        gateway.receive(extended_envelope(E12_ISSUE))
        normal = gateway.receive(modern_header_envelope("I-AFTER-E12", "B", 4))
        assert normal.outcome == "confirmed"
        old_kinds = {d.kind for d in gateway.old.deliveries}
        assert "undeliverable_receipt" in old_kinds
        assert "compatibility" in old_kinds


class test_DeduplicationAndIssueKeys:
    def test_same_issue_cross_generation_equivalent_has_one_receipt(self, gateway):
        first = gateway.receive(legacy_envelope("I-DUP", "B", 4, message_id="M-1"))
        second = gateway.receive(modern_header_envelope("I-DUP", "B", 4, message_id="M-2"))
        assert first.outcome == "confirmed"
        assert second.outcome == "duplicate"
        assert second.receipt is first.receipt
        assert len(gateway.receipts("I-DUP")) == 1
        assert gateway.receipt_for_issue("I-DUP").duplicate_message_ids == ["M-2"]
        assert len(gateway.deliveries(issue_no="I-DUP")) == 2

    def test_equivalent_extended_reformat_does_not_rewarehouse(self, gateway):
        first = gateway.receive(extended_envelope("I-E", carrier="headers"))
        second = gateway.receive(extended_envelope("I-E", carrier="body", message_id="M-E2"))
        assert first.outcome == "confirmed"
        assert second.outcome == "duplicate"
        assert len(gateway.receipts("I-E")) == 1
        assert len(gateway.new.for_issue("I-E")) == 1
        assert len(gateway.old.for_issue("I-E")) == 1

    def test_different_issue_numbers_same_position_deliver_separately(self, gateway):
        gateway.receive(legacy_envelope("I-1", "B", 4))
        gateway.receive(modern_header_envelope("I-2", "B", 4))
        assert len(gateway.receipts()) == 2
        assert len(gateway.deliveries(issue_no="I-1")) == 2
        assert len(gateway.deliveries(issue_no="I-2")) == 2

    def test_same_issue_different_position_keeps_confirmed_original(self, gateway):
        first = gateway.receive(legacy_envelope(MISMATCH_ISSUE, "A", 3, message_id="M-KEEP"))
        second = gateway.receive(modern_header_envelope(MISMATCH_ISSUE, "B", 4, message_id="M-LATER"))
        assert first.outcome == "confirmed"
        assert second.outcome == "conflict"
        assert gateway.allocation_for(MISMATCH_ISSUE) == {
            "kind": "position", "warehouse": "A", "bin": 3}
        record = gateway.conflicts(MISMATCH_ISSUE)[0]
        assert record.reason == "same_issue_position_mismatch"
        assert record.kept_message_id == "M-KEEP"
        assert record.later_message_id == "M-LATER"
        assert len(gateway.deliveries(issue_no=MISMATCH_ISSUE)) == 2
        assert all(d.allocation == {"kind": "position", "warehouse": "A", "bin": 3}
                   for d in gateway.deliveries(issue_no=MISMATCH_ISSUE))


class test_SubscriptionSignOffAndReconnect:
    def test_confirm_is_idempotent_and_records_ack(self, gateway):
        gateway.receive(modern_header_envelope("I-ACK", "B", 4))
        delivery = gateway.receive_pending("new")[0]
        confirmed = gateway.confirm("new", delivery.delivery_id)
        assert confirmed.status == "confirmed"
        again = gateway.confirm("new", delivery.delivery_id)
        assert again.status == "confirmed"
        receipt = gateway.receipt_for_issue("I-ACK")
        assert receipt.acknowledgements["new"] == delivery.delivery_id

    def test_disconnected_subscription_receives_nothing_until_reconnect(self, gateway):
        gateway.disconnect("old")
        gateway.receive(modern_header_envelope("I-DOWN", "B", 4))
        assert gateway.receive_pending("old") == []
        assert gateway.old.queued()[0].issue_no == "I-DOWN"
        gateway.connect("old")
        delivered = gateway.receive_pending("old")
        assert len(delivered) == 1 and delivered[0].issue_no == "I-DOWN"
        gateway.confirm("old", delivered[0].delivery_id)
        assert any(d.issue_no == "I-DOWN" and d.is_signed for d in gateway.old.signed_messages())

    def test_recovery_timeline_e12_receipt_then_b4_no_duplicate_e12(self, tmp_path):
        state_path = str(tmp_path / "state.json")
        gateway = MigrationGateway(state_path)
        gateway.disconnect("old")

        e12 = gateway.receive(extended_envelope(E12_ISSUE))
        e12_new_delivery = gateway.new.for_issue(E12_ISSUE)[0]
        gateway.receive_pending("new")
        gateway.confirm("new", e12_new_delivery.delivery_id)
        assert e12.outcome == "confirmed"
        assert gateway.old.for_issue(E12_ISSUE)[0].kind == "undeliverable_receipt"

        gateway.receive(modern_header_envelope("B4-RC", "B", 4))
        gateway.receive_and_confirm("new")

        reopened = MigrationGateway.reopen(state_path)
        assert reopened.old.connected is False
        assert {d.issue_no for d in reopened.old.queued()} == {E12_ISSUE, "B4-RC"}
        assert any(d.issue_no == E12_ISSUE and d.is_signed
                   for d in reopened.new.signed_messages())

        reopened.connect("old")
        recovered = reopened.receive_pending("old")
        assert [d.issue_no for d in recovered] == [E12_ISSUE, "B4-RC"]
        for delivery in recovered:
            reopened.confirm("old", delivery.delivery_id)

        e12_again = reopened.receive(extended_envelope(
            E12_ISSUE, carrier="body", message_id="M-E12-DUP"))
        assert e12_again.outcome == "duplicate"
        assert len(reopened.new.for_issue(E12_ISSUE)) == 1
        assert sum(1 for d in reopened.new.signed_messages() if d.issue_no == E12_ISSUE) == 1

        other = reopened.receive(legacy_envelope("I-OTHER", "C", 2))
        reopened.receive_and_confirm("old")
        reopened.receive_and_confirm("new")
        assert other.outcome == "confirmed"
        assert len(reopened.old.signed_messages()) >= 3
        assert len(reopened.new.signed_messages()) >= 3


class test_PersistenceRestart:
    def test_state_survives_restart_with_conflicts_receipts_and_status(self, tmp_path):
        state_path = str(tmp_path / "ledger.json")
        gateway = MigrationGateway(state_path)
        gateway.receive(mixed_conflict_envelope(CF_ISSUE))
        gateway.receive(modern_header_envelope("I-PERSIST", "B", 4))
        delivery = gateway.receive_pending("new")[0]
        gateway.confirm("new", delivery.delivery_id)
        gateway.disconnect("old")
        gateway.receive(extended_envelope(E12_ISSUE))
        assert Path(state_path).exists()

        reopened = MigrationGateway.reopen(state_path)
        assert len(reopened.conflicts(CF_ISSUE)) == 1
        assert reopened.allocation_for("I-PERSIST")["warehouse"] == "B"
        assert len(reopened.receipts()) == 2
        assert any(d.issue_no == "I-PERSIST" and d.is_signed
                   for d in reopened.new.signed_messages())
        old_e12 = reopened.old.for_issue(E12_ISSUE)[0]
        assert old_e12.kind == "undeliverable_receipt"
        assert old_e12.status == "queued"
        assert reopened.old.connected is False

        reopened.connect("old")
        recovered = reopened.receive_pending("old")
        assert [d.kind for d in recovered] == ["compatibility", "undeliverable_receipt"]
        # Ordering note: I-PERSIST was ingested before E12, so its compat
        # delivery is first in the old queue.
        assert recovered[0].outgoing["body"] == {"warehouse": "B", "bin": 4}

    def test_memory_store_restart_clone(self):
        gateway = MigrationGateway()
        gateway.receive(legacy_envelope("I-MEM", "A", 1))
        clone = gateway.restart()
        assert clone is not gateway
        assert clone.receipt_for_issue("I-MEM") is not None


class test_QuerySurface:
    def test_signed_records_expose_original_envelope_and_issue(self, gateway):
        gateway.receive(modern_header_envelope("I-Q", "B", 4, message_id="M-Q"))
        gateway.receive_and_confirm("old")
        signed = gateway.signed_messages("old")
        record = signed[0]
        assert isinstance(record, Delivery)
        assert record.issue_no == "I-Q"
        assert record.message_id == "M-Q"
        assert record.original_envelope["issue_no"] == "I-Q"
        assert record.original_envelope["headers"]["bin"] == 4

    def test_report_is_json_serializable_with_sections(self, gateway):
        gateway.receive(mixed_conflict_envelope(CF_ISSUE))
        gateway.receive(modern_header_envelope("I-R", "B", 4))
        report = gateway.report()
        encoded = json.dumps(report, ensure_ascii=False)
        assert json.loads(encoded) == report
        assert "old" in report["subscriptions"] and "new" in report["subscriptions"]
        assert len(report["conflicts"]) == 1
        assert report["confirmed_allocations"]["I-R"] == {
            "kind": "position", "warehouse": "B", "bin": 4}
        assert "B/4" in gateway.to_json() or '"bin": 4' in gateway.to_json()

    def test_subscription_alias_lookup(self, gateway):
        assert gateway.subscription("legacy") is gateway.old
        assert gateway.subscription("modern") is gateway.new
        assert gateway.legacy is gateway.old and gateway.modern is gateway.new
        with pytest.raises(KeyError):
            gateway.subscription("unknown")


class test_FacadeAliasesAndShims:
    def test_package_aliases_are_the_same_facade(self):
        import position_migration as pkg

        assert pkg.Gateway is MigrationGateway
        assert pkg.MigrationRouter is MigrationGateway
        assert pkg.WarehouseMigration is MigrationGateway
        assert pkg.PositionAllocationService is MigrationGateway
        assert pkg.LegacySubscription is pkg.Subscription
        assert pkg.Conflict is ConflictRecord
        assert pkg.Receipt is WarehouseReceipt

    def test_root_shim_modules_export_facade(self):
        import solution
        import warehouse_migration
        import position_allocation
        import gsb1109_personal_63112

        assert solution.MigrationGateway is MigrationGateway
        assert warehouse_migration.MigrationGateway is MigrationGateway
        assert position_allocation.MigrationGateway is MigrationGateway
        assert gsb1109_personal_63112.MigrationGateway is MigrationGateway
        assert warehouse_migration.Position is Position
        assert position_allocation.ExtendedAllocation is ExtendedAllocation


def test_full_narrative_checklist_passes(tmp_path):
    result = run_narrative(str(tmp_path / "narrative-state.json"))
    failures = [check.line() for check in result.failed()]
    assert result.all_passed, "\n".join(failures)
    assert result.reopen_count == 2
    assert len(result.checks) >= 30
