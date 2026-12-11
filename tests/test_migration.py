"""Tests for versioned work-order migration (`cattrs.migration`)."""

import pytest

from cattrs.migration import (
    BatchResult,
    Envelope,
    MigrationConverter,
    PendingItem,
    RestorationError,
    WorkOrderV1,
    WorkOrderV2,
    migrate_to_v2,
)


@pytest.fixture
def converter() -> MigrationConverter:
    return MigrationConverter()


class TestOpeningBothVersions:
    """Old finished products and new work orders open side by side."""

    def test_old_finished_product_opens_as_v1(self, converter):
        order = converter.structure({"mark": "007"}, WorkOrderV1)

        assert order.mark == "007"

    def test_new_work_order_opens_as_v2(self, converter):
        order = converter.structure({"mark": 7, "legacy_mark": "007"}, WorkOrderV2)

        assert order.mark == 7
        assert order.legacy_mark == "007"

    def test_new_work_order_without_legacy_slot_opens(self, converter):
        order = converter.structure({"mark": 7}, WorkOrderV2)

        assert order.mark == 7
        assert order.legacy_mark is None

    def test_old_inner_package_migrates_into_v2(self, converter):
        order = converter.structure({"mark": "007"}, WorkOrderV2)

        assert order.mark == 7
        assert order.legacy_mark == "007"


class TestBothOpeningOrders:
    """Both opening orders read back the same 3-digit label and number 7."""

    def test_inner_first_then_migration(self, converter):
        payload = {"version": 2, "order": {"mark": "007"}}

        inner_v1 = converter.structure(payload["order"], WorkOrderV1)
        envelope = Envelope(version=payload["version"], order=migrate_to_v2(inner_v1))

        assert envelope.order.mark == 7
        assert envelope.order.legacy_mark == "007"

    def test_outer_first_through_converter(self, converter):
        envelope = converter.structure(
            {"version": 2, "order": {"mark": "007"}}, Envelope
        )

        assert envelope.version == 2
        assert envelope.order.mark == 7
        assert envelope.order.legacy_mark == "007"

    def test_both_orders_agree(self, converter):
        payload = {"version": 2, "order": {"mark": "007"}}

        inner_first = Envelope(
            version=payload["version"],
            order=migrate_to_v2(converter.structure(payload["order"], WorkOrderV1)),
        )
        outer_first = converter.structure(payload, Envelope)

        assert inner_first == outer_first
        assert outer_first.order.legacy_mark == "007"
        assert len(outer_first.order.legacy_mark) == 3
        assert outer_first.order.mark == 7


class TestUnstructuring:
    """Emitted items keep the inner and outer declarations distinguishable."""

    def test_envelope_unstructure_separates_inner_and_outer(self, converter):
        envelope = Envelope(version=2, order=WorkOrderV2(mark=7, legacy_mark="007"))

        payload = converter.unstructure(envelope)

        assert payload == {
            "version": 2,
            "order": {"mark": 7, "legacy_mark": "007"},
        }
        assert payload["version"] == 2  # outer declaration
        assert isinstance(payload["order"]["mark"], int)  # inner declaration

    def test_default_entries_need_no_migration_version(self, converter):
        order = WorkOrderV2(mark=7, legacy_mark="007")

        assert converter.unstructure(order) == {"mark": 7, "legacy_mark": "007"}
        assert converter.unstructure(WorkOrderV1("007")) == {"mark": "007"}
        assert converter.unstructure_as(order, 2) == {
            "mark": 7,
            "legacy_mark": "007",
        }


class TestReissuingUnderHistoricalContract:
    """Version 1 re-issue requires the preserved printed label."""

    def test_bare_measurement_is_not_reissued_as_guessed_print(self, converter):
        with pytest.raises(RestorationError) as exc_info:
            converter.unstructure_as(WorkOrderV2(mark=7), 1)

        assert exc_info.value.attribute == "mark"
        assert "mark" in str(exc_info.value)

    def test_confirmed_label_reissues_and_reads_back(self, converter):
        payload = converter.unstructure_as(WorkOrderV2(mark=7, legacy_mark="007"), 1)

        assert payload == {"mark": "007"}
        reopened = converter.structure(payload, WorkOrderV1)
        assert reopened.mark == "007"

    def test_reissue_uses_evidence_not_reconstruction(self, converter):
        # The measurement 8 would reconstruct as "008"; the preserved
        # label "007" is the only acceptable evidence.
        payload = converter.unstructure_as(WorkOrderV2(mark=8, legacy_mark="007"), 1)

        assert payload == {"mark": "007"}

    def test_v1_order_reissues_directly(self, converter):
        assert converter.unstructure_as(WorkOrderV1("007"), 1) == {"mark": "007"}

    def test_unknown_version_rejected(self, converter):
        with pytest.raises(ValueError):
            converter.unstructure_as(WorkOrderV2(mark=7, legacy_mark="007"), 3)


class TestMixedBatches:
    """Batch errors only hold the related items for review."""

    def test_mixed_batch_isolates_failures(self, converter):
        result = converter.open_batch(
            [
                {"version": 2, "order": {"mark": 7, "legacy_mark": "007"}},
                {"version": 2, "order": {"mark": "007"}},  # old inner package
                {"version": 2, "order": {"mark": "not-a-number"}},
            ]
        )

        assert isinstance(result, BatchResult)
        assert [e.order.mark for e in result.confirmed] == [7, 7]
        assert [e.order.legacy_mark for e in result.confirmed] == ["007", "007"]

        assert len(result.pending) == 1
        pending = result.pending[0]
        assert isinstance(pending, PendingItem)
        assert pending.index == 2
        assert pending.payload == {"version": 2, "order": {"mark": "not-a-number"}}
        assert isinstance(pending.error, Exception)

    def test_confirmed_items_remain_queryable_after_failures(self, converter):
        result = converter.open_batch(
            [
                {"version": 1, "order": {"mark": "007"}},
                {"order": {"mark": "007"}},  # missing outer version
            ]
        )

        assert len(result.pending) == 1
        assert len(result.confirmed) == 1
        confirmed = result.confirmed[0]
        assert confirmed.version == 1
        assert confirmed.order.mark == 7
        assert confirmed.order.legacy_mark == "007"
        # The confirmed item can still be re-issued under either contract.
        assert converter.unstructure_as(confirmed.order, 1) == {"mark": "007"}
        assert converter.unstructure(confirmed) == {
            "version": 1,
            "order": {"mark": 7, "legacy_mark": "007"},
        }
