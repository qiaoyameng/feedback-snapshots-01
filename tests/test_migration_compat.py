"""Verification suite for the v1-grams / v2-quantity compatibility migration.

Every clause of the task brief is covered by a focused test:

* unit equivalence and the display-unit incident (canonical grams never move);
* equivalent dual writes collapsed to one entity with two source provenances;
* interleaved resubmission and request-id retries;
* conflicts naming both sources and both normalized values;
* explicit revocation is the only thing that empties the real quantity;
* absent fields / absent nested sub-objects are no-ops (rollback incident);
* history and same-named quantities on another device do not cross-contaminate;
* close/reopen after writing only one side; old report and new ledger reconcile;
* rollback export/replay with explicit clears and idempotent retries;
* streaming backfill with cursor retries and the 64 MiB / p95 budgets.

The end-to-end narrative itself is also executed through
``marshmallow.migration.acceptance.run_acceptance`` and the
``examples/migration_acceptance.py`` CLI.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

import marshmallow.migration as migration_package
from marshmallow import Schema, ValidationError
from marshmallow.migration import (
    BackfillRunner,
    CompatibilityGateway,
    ConflictOutSchema,
    EntityId,
    LedgerBackfillSink,
    ListOldSource,
    MigrationCohort,
    NewLedgerRowSchema,
    NewRequestSchema,
    OldReportRowSchema,
    OldRequestSchema,
    Quantity,
    QuantityError,
    ReconciliationLedger,
    Source,
    SqliteOldSource,
    detect_version,
    measure_old_request_overhead,
    measure_retry_memory,
    run_acceptance,
)
from marshmallow.migration.backfill import OldRecord
from marshmallow.migration.quantity import MIB, RETRY_EXTRA_PEAK_LIMIT_BYTES, Unit

W = "wh-main"
A = "scale-A"
B = "scale-B"
RICE = "rice"


def v1_payload(
    request_id: str,
    item: str = "rice",
    grams: object = 1250,
    *,
    device: str = A,
    warehouse: str = W,
    **extra: object,
) -> dict:
    payload: dict[str, object] = {
        "request_id": request_id,
        "warehouse_id": warehouse,
        "device_id": device,
        "item_id": item,
        "metric": "weight",
        "grams": grams,
    }
    payload.update(extra)
    return payload


def v2_payload(
    request_id: str,
    item: str = "rice",
    amount: object = "1.25",
    unit: str = "kg",
    *,
    device: str = A,
    warehouse: str = W,
    quantity: dict[str, object] | None = None,
    **extra: object,
) -> dict:
    payload: dict[str, object] = {
        "request_id": request_id,
        "warehouse_id": warehouse,
        "device_id": device,
        "item_id": item,
        "metric": "weight",
        "quantity": quantity
        if quantity is not None
        else {"amount": amount, "unit": unit},
    }
    payload.update(extra)
    return payload


@pytest.fixture
def gateway() -> CompatibilityGateway:
    return CompatibilityGateway(ReconciliationLedger(), cohort=MigrationCohort.all())


@pytest.fixture
def journal_path(tmp_path: Path) -> Path:
    return tmp_path / "journal.jsonl"


def reopen_gateway(journal_path: Path) -> CompatibilityGateway:
    ledger = ReconciliationLedger(journal_path)
    return CompatibilityGateway(ledger, cohort=MigrationCohort.all())


# --------------------------------------------------------------------------- #
# Quantity / unit core
# --------------------------------------------------------------------------- #


class TestQuantityNormalization:
    def test_metric_forms_are_the_same_physical_quantity(self) -> None:
        grams = Quantity(1250, "g")
        kilograms = Quantity("1.25", "kg")
        milligrams = Quantity("1250000", "mg")
        tonnes = Quantity("0.00125", "t")
        assert grams.to_grams() == Decimal(1250)
        assert kilograms.to_grams() == Decimal("1250.00")
        assert milligrams.to_grams() == Decimal(1250)
        assert tonnes.to_grams() == Decimal("1250.000000")
        assert grams.equivalent(kilograms)
        assert kilograms.equivalent(milligrams)
        assert milligrams.equivalent(tonnes)

    def test_imperial_units_use_exact_decimal_factors(self) -> None:
        assert Quantity(1, "lb").to_grams() == Decimal("453.59237")
        assert Quantity(16, "oz").to_grams() == Decimal("453.59237")
        assert Quantity(1, "lb").equivalent(Quantity(16, "oz"))

    @pytest.mark.parametrize(
        ("raw_unit", "canonical_unit"),
        [
            ("g", Unit.GRAM),
            ("grams", Unit.GRAM),
            ("克", Unit.GRAM),
            ("kg", Unit.KILOGRAM),
            ("kilograms", Unit.KILOGRAM),
            ("公斤", Unit.KILOGRAM),
            ("千克", Unit.KILOGRAM),
            ("mg", Unit.MILLIGRAM),
            ("毫克", Unit.MILLIGRAM),
            ("t", Unit.TONNE),
            ("吨", Unit.TONNE),
            ("lb", Unit.POUND),
            ("磅", Unit.POUND),
            ("oz", Unit.OUNCE),
            ("盎司", Unit.OUNCE),
        ],
    )
    def test_unit_aliases(self, raw_unit: str, canonical_unit: Unit) -> None:
        assert Quantity(1, raw_unit).unit is canonical_unit

    def test_decimal_str_coercion_avoids_float_drift(self) -> None:
        # JSON parses 0.1 as float; our field coerces via str() -> "0.1".
        assert Quantity(0.1, "kg").to_grams() == Decimal("100.0")
        assert Quantity("0.1", "kg").to_grams() == Decimal(100)

    def test_display_conversion_is_reversible(self) -> None:
        canonical = Quantity("1250.5", "g")
        rendered = canonical.as_unit("kg")
        assert rendered.amount == Decimal("1.2505")
        assert rendered.unit is Unit.KILOGRAM
        back = rendered.as_unit("g")
        assert back.equivalent(canonical)

    @pytest.mark.parametrize("bad", ["stone", "hand", "", "gramm"])
    def test_unknown_unit_raises(self, bad: str) -> None:
        with pytest.raises(QuantityError):
            Quantity(1, bad)

    @pytest.mark.parametrize("bad_value", [-1, "not-a-number", True, float("nan")])
    def test_invalid_amounts_rejected(self, bad_value: object) -> None:
        with pytest.raises(QuantityError):
            Quantity(bad_value, "g")

    def test_zero_is_a_measurement_distinct_from_clear(self) -> None:
        zero = Quantity(0, "g")
        assert zero.to_grams() == Decimal(0)
        assert not zero.equivalent(Quantity(1, "g"))


# --------------------------------------------------------------------------- #
# Marshmallow wire contracts (actual request/response verification)
# --------------------------------------------------------------------------- #


class TestWireSchemas:
    def test_old_request_loads_number_and_string_grams(self) -> None:
        loaded = OldRequestSchema().load(v1_payload("req-1", grams=1250))
        assert loaded["grams"] == Decimal(1250)
        loaded_str = OldRequestSchema().load(v1_payload("req-2", grams="1250.5"))
        assert loaded_str["grams"] == Decimal("1250.5")

    def test_old_request_omits_missing_grams_but_accepts_null(self) -> None:
        loaded = OldRequestSchema().load(v1_payload("req-3") | {"grams": None})
        assert loaded["grams"] is None
        without = {
            key: value for key, value in v1_payload("req-4").items() if key != "grams"
        }
        loaded_missing = OldRequestSchema().load(without)
        assert "grams" not in loaded_missing

    def test_new_request_loads_nested_quantity(self) -> None:
        loaded = NewRequestSchema().load(v2_payload("req-5"))
        assert loaded["quantity"]["amount"] == Decimal("1.25")
        assert loaded["quantity"]["unit"] == "kg"

    def test_new_request_rejects_unknown_unit_with_field_error(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            NewRequestSchema().load(v2_payload("req-6", unit="stone"))
        messages = exc_info.value.messages
        assert "unit" in messages["quantity"]
        assert "unknown unit" in messages["quantity"]["unit"][0]

    def test_new_request_rejects_non_numeric_amount(self) -> None:
        with pytest.raises(ValidationError):
            NewRequestSchema().load(
                v2_payload("req-7", quantity={"amount": "lots", "unit": "g"})
            )

    @pytest.mark.parametrize(
        "payload",
        [
            {"request_id": "r", "warehouse_id": W, "device_id": A},  # missing item
            {
                "request_id": "",
                "warehouse_id": W,
                "device_id": A,
                "item_id": "rice",
                "grams": 1,
            },
        ],
    )
    def test_identity_fields_required(self, payload: dict) -> None:
        with pytest.raises(ValidationError):
            OldRequestSchema().load(payload)

    def test_detect_version_by_shape_and_hint(self) -> None:
        assert detect_version(v1_payload("r")) == "v1"
        assert detect_version(v2_payload("r")) == "v2"
        assert detect_version({"api_version": "2", "grams": 1}) == "v2"
        assert detect_version({"api_version": "old", "quantity": {}}) == "v1"
        with pytest.raises(ValidationError):
            detect_version({"request_id": "r"})

    def test_response_rows_are_json_native_and_round_trip(self) -> None:
        old_row = OldReportRowSchema().dump(
            {
                "warehouse_id": W,
                "device_id": A,
                "item_id": "rice",
                "metric": "weight",
                "status": "valued",
                "grams": Decimal(1250),
                "updated_at": "t",
                "revoked_at": None,
            }
        )
        assert old_row["grams"] == 1250
        assert json.loads(json.dumps(old_row)) == old_row

        new_row = NewLedgerRowSchema().dump(
            {
                "warehouse_id": W,
                "device_id": A,
                "item_id": "rice",
                "metric": "weight",
                "status": "valued",
                "quantity": {"amount": Decimal("1.25"), "unit": "kg"},
                "canonical_grams": Decimal(1250),
                "canonical_source": "v2",
                "sources": ["v1", "v2"],
                "version": 3,
                "updated_at": "t",
                "revoked_at": None,
            }
        )
        assert new_row["quantity"] == {"amount": "1.25", "unit": "kg"}
        assert new_row["canonical_grams"] == "1250"
        assert json.loads(json.dumps(new_row)) == new_row

        conflict = ConflictOutSchema().dump(
            {
                "id": "conflict-r",
                "warehouse_id": W,
                "device_id": A,
                "item_id": "oil",
                "metric": "weight",
                "at": "t",
                "status": "open",
                "entries": [
                    {
                        "source": "v1",
                        "grams": "1000",
                        "quantity": {"amount": "1000", "unit": "g"},
                    },
                    {
                        "source": "v2",
                        "grams": "2000",
                        "quantity": {"amount": "2", "unit": "kg"},
                    },
                ],
                "resolution": None,
            }
        )
        assert {entry["source"] for entry in conflict["entries"]} == {"v1", "v2"}
        assert json.loads(json.dumps(conflict)) == conflict

    def test_real_json_body_round_trip_through_gateway(
        self, gateway: CompatibilityGateway
    ) -> None:
        body = json.loads(json.dumps(v2_payload("json-v2", amount=1.25, unit="kg")))
        response = gateway.handle(body)
        assert response["outcome"] == "created"
        # The full write response must itself be JSON serializable (real HTTP reply).
        encoded = json.dumps(response)
        decoded = json.loads(encoded)
        assert decoded["old_response"]["grams"] == 1250


# --------------------------------------------------------------------------- #
# Reconciliation semantics
# --------------------------------------------------------------------------- #


class TestDualWriteReconciliation:
    def test_equivalent_dual_write_is_one_entity_two_sources(
        self, gateway: CompatibilityGateway
    ) -> None:
        first = gateway.handle_v1(v1_payload("r1", grams=1250))
        second = gateway.handle_v2(v2_payload("r2", amount="1.25", unit="kg"))
        assert first["outcome"] == "created"
        assert second["outcome"] == "reconciled"
        assert second["equivalent"] is True

        states = gateway.ledger.states(warehouse=W)
        assert len(states) == 1
        state = states[0]
        assert state.canonical_grams == Decimal(1250)
        assert set(state.claims) == {Source.V1, Source.V2}

        old_report = gateway.old_report(W)
        new_ledger = gateway.new_ledger(W)
        assert len(old_report) == 1 and len(new_ledger) == 1
        assert Decimal(str(old_report[0]["grams"])) == Decimal(1250)
        assert Decimal(new_ledger[0]["canonical_grams"]) == Decimal(1250)
        assert new_ledger[0]["quantity"]["amount"] == "1.25"

    def test_interleaved_resubmission_and_retry_are_idempotent(
        self, gateway: CompatibilityGateway
    ) -> None:
        sequence = [
            ("v1", v1_payload("seq-1", RICE, 1250)),
            ("v2", v2_payload("seq-2", "rice", "1.25", "kg")),
            ("v1", v1_payload("seq-1", "rice", 1250)),  # exact retry
            ("v2", v2_payload("seq-3", "rice", "1250000", "mg")),
            ("v1", v1_payload("seq-4", "rice", "1250")),
            ("v2", v2_payload("seq-2", "rice", "1.25", "kg")),  # exact retry
        ]
        outcomes = []
        for version, payload in sequence:
            result = (
                gateway.handle_v1(payload)
                if version == "v1"
                else gateway.handle_v2(payload)
            )
            outcomes.append(result["outcome"])

        assert outcomes == [
            "created",
            "reconciled",
            "duplicate",
            "reconciled",
            "reconciled",
            "duplicate",
        ]
        assert len(gateway.ledger.states(warehouse=W)) == 1
        state = gateway.ledger.get_state(EntityId(W, A, RICE))
        assert state.canonical_grams == Decimal(1250)
        # Retried request ids never increment claim counts.
        assert state.claims[Source.V1].claim_count == 2
        assert state.claims[Source.V2].claim_count == 2

    def test_display_unit_change_never_reduces_old_readback(
        self, gateway: CompatibilityGateway
    ) -> None:
        # New side writes 1.25 kg; the incident was changing the *display* unit
        # and the old reader interpreting the rendered number as grams.
        gateway.handle_v2(v2_payload("kg-write", amount="1.25", unit="kg"))
        for unit in ("g", "kg", "mg", "lb", "oz"):
            row = gateway.new_ledger(W, unit=unit)[0]
            assert Quantity(
                row["quantity"]["amount"], row["quantity"]["unit"]
            ).to_grams() == Decimal(1250)
            # Every old-style read after any display re-render stays 1250 g.
            assert Decimal(str(gateway.old_report(W)[0]["grams"])) == Decimal(1250)

    def test_only_display_rendering_changes_without_touching_canonical(
        self, gateway: CompatibilityGateway
    ) -> None:
        gateway.handle_v1(v1_payload("old-write", item="flour", grams=500))
        before = gateway.ledger.states(warehouse=W)[0].canonical_grams
        gateway.new_ledger(W, unit="kg")
        gateway.new_ledger(W, unit="mg")
        gateway.new_ledger(W, unit="lb")
        after = gateway.ledger.states(warehouse=W)[0].canonical_grams
        assert before == after == Decimal(500)


class TestConflicts:
    def test_conflict_names_both_sources_and_values(
        self, gateway: CompatibilityGateway
    ) -> None:
        gateway.handle_v1(v1_payload("c1", item="oil", grams=1000))
        response = gateway.handle_v2(
            v2_payload("c2", item="oil", amount="2", unit="kg")
        )
        assert response["outcome"] == "conflict"
        conflict = response["conflict"]
        assert conflict["id"] == "conflict-c2"
        sources = {entry["source"] for entry in conflict["entries"]}
        grams = {Decimal(entry["grams"]) for entry in conflict["entries"]}
        assert sources == {"v1", "v2"}
        assert grams == {Decimal(1000), Decimal(2000)}
        labels = {entry["interface"] for entry in conflict["entries"]}
        assert labels == {"old-grams-api", "new-quantity-api"}
        # Original wire fragments are preserved for audit.
        assert conflict["entries"][0]["payload"]["grams"] == 1000
        assert conflict["entries"][1]["payload"]["quantity"]["unit"] == "kg"

    def test_conflict_keeps_canonical_until_explicit_resolution(
        self, gateway: CompatibilityGateway
    ) -> None:
        gateway.handle_v1(v1_payload("c1", item="oil", grams=1000))
        conflict_resp = gateway.handle_v2(
            v2_payload("c2", item="oil", amount="2", unit="kg")
        )
        oil_old = next(row for row in gateway.old_report(W) if row["item_id"] == "oil")
        assert Decimal(str(oil_old["grams"])) == Decimal(1000)

        resolved = gateway.ledger.resolve_conflict(
            conflict_resp["conflict"]["id"],
            request_id="resolve-1",
            choice=Source.V2,
        )
        assert resolved.outcome.value == "resolved"
        oil_old_after = next(
            row for row in gateway.old_report(W) if row["item_id"] == "oil"
        )
        assert Decimal(str(oil_old_after["grams"])) == Decimal(2000)
        open_conflicts = gateway.conflicts(warehouse_id=W, open_only=True)
        assert open_conflicts == []

    def test_resolve_conflict_by_explicit_grams(
        self, gateway: CompatibilityGateway
    ) -> None:
        gateway.handle_v1(v1_payload("c1", item="oil", grams=1000))
        conflict_resp = gateway.handle_v2(
            v2_payload("c2", item="oil", amount="2", unit="kg")
        )
        gateway.ledger.resolve_conflict(
            conflict_resp["conflict"]["id"], request_id="resolve-2", grams="1500"
        )
        state = gateway.ledger.get_state(EntityId(W, A, "oil"))
        assert state.canonical_grams == Decimal(1500)


class TestClearAndAbsence:
    def test_explicit_v1_revoke_empties_quantity(
        self, gateway: CompatibilityGateway
    ) -> None:
        gateway.handle_v1(v1_payload("w1", item="flour", grams=500))
        response = gateway.handle_v1(
            v1_payload("clr1", "flour", None, revoke=True, action="revoke")
        )
        assert response["outcome"] == "revoked"
        row = next(row for row in gateway.old_report(W) if row["item_id"] == "flour")
        assert row["status"] == "cleared" and row["grams"] is None
        new_row = next(
            row for row in gateway.new_ledger(W) if row["item_id"] == "flour"
        )
        assert new_row["status"] == "cleared" and new_row["quantity"] is None

    def test_explicit_v2_null_quantity_is_revocation(
        self, gateway: CompatibilityGateway
    ) -> None:
        gateway.handle_v2(v2_payload("w1", item="honey", amount="300", unit="g"))
        response = gateway.handle_v2(
            {
                "request_id": "clr2",
                "warehouse_id": W,
                "device_id": A,
                "item_id": "honey",
                "metric": "weight",
                "quantity": None,
            }
        )
        assert response["outcome"] == "revoked"
        state = gateway.ledger.get_state(EntityId(W, A, "honey"))
        assert state.status.value == "cleared" and state.canonical_grams is None

    def test_absent_v2_subobject_preserves_value(
        self, gateway: CompatibilityGateway
    ) -> None:
        gateway.handle_v1(v1_payload("w1", item="sugar", grams=750))
        response = gateway.handle_v2(
            {
                "request_id": "absent-q",
                "warehouse_id": W,
                "device_id": A,
                "item_id": "sugar",
                "metric": "weight",
                "note": "no quantity sub-object",
            }
        )
        assert response["outcome"] == "preserved"
        state = gateway.ledger.get_state(EntityId(W, A, "sugar"))
        assert state.canonical_grams == Decimal(750)

    def test_absent_v1_field_preserves_cleared_tombstone(
        self, gateway: CompatibilityGateway
    ) -> None:
        # The exact rollback incident: explicit clear first, then a rollback
        # envelope that accidentally omits the grams field.
        gateway.handle_v1(v1_payload("w1", item="flour", grams=500))
        gateway.handle_v1(v1_payload("clr", "flour", None, revoke=True))
        omitted = {
            "request_id": "rollback-omit",
            "warehouse_id": W,
            "device_id": A,
            "item_id": "flour",
            "metric": "weight",
        }
        response = gateway.handle_v1(omitted)
        assert response["outcome"] == "preserved"
        row = next(row for row in gateway.old_report(W) if row["item_id"] == "flour")
        assert row["status"] == "cleared" and row["grams"] is None

    def test_explicit_zero_measurement_is_not_a_clear(
        self, gateway: CompatibilityGateway
    ) -> None:
        response = gateway.handle_v1(v1_payload("zero", item="empty-bin", grams=0))
        assert response["outcome"] == "created"
        row = next(
            row for row in gateway.old_report(W) if row["item_id"] == "empty-bin"
        )
        assert row["status"] == "valued" and row["grams"] == 0

    def test_new_measurement_after_clear_repopulates(
        self, gateway: CompatibilityGateway
    ) -> None:
        gateway.handle_v1(v1_payload("w1", item="flour", grams=500))
        gateway.handle_v1(v1_payload("clr", "flour", None, revoke=True))
        response = gateway.handle_v2(
            v2_payload("rewrite", item="flour", amount="0.25", unit="kg")
        )
        assert response["outcome"] == "repopulated"
        row = next(row for row in gateway.old_report(W) if row["item_id"] == "flour")
        assert row["status"] == "valued" and Decimal(str(row["grams"])) == Decimal(250)


class TestIsolationAndHistory:
    def test_same_named_quantity_on_another_device_is_separate(
        self, gateway: CompatibilityGateway
    ) -> None:
        gateway.handle_v1(v1_payload("a1", "rice", 1250, device=A))
        gateway.handle_v1(v1_payload("b1", "rice", 2000, device=B))
        rows = gateway.old_report(W)
        assert len(rows) == 2
        by_device = {row["device_id"]: Decimal(str(row["grams"])) for row in rows}
        assert by_device == {A: Decimal(1250), B: Decimal(2000)}

        state_a = gateway.ledger.get_state(EntityId(W, A, RICE))
        state_b = gateway.ledger.get_state(EntityId(W, B, RICE))
        assert state_a.canonical_grams == Decimal(1250)
        assert state_b.canonical_grams == Decimal(2000)

    def test_warehouse_scope_isolation(self, gateway: CompatibilityGateway) -> None:
        gateway.handle_v1(v1_payload("w1", "rice", 100, warehouse="wh-a"))
        gateway.handle_v1(v1_payload("w2", "rice", 200, warehouse="wh-b"))
        assert len(gateway.old_report("wh-a")) == 1
        assert Decimal(str(gateway.old_report("wh-a")[0]["grams"])) == Decimal(100)
        assert Decimal(str(gateway.old_report("wh-b")[0]["grams"])) == Decimal(200)

    def test_history_is_scoped_to_entity(self, gateway: CompatibilityGateway) -> None:
        gateway.handle_v1(v1_payload("r1", "rice", 1250, device=A))
        gateway.handle_v2(v2_payload("r2", "rice", "1.25", "kg", device=A))
        gateway.handle_v1(v1_payload("f1", "flour", 500, device=A))
        gateway.handle_v1(v1_payload("b1", "rice", 2000, device=B))

        rice_a_history = gateway.history(EntityId(W, A, "rice"))
        flour_history = gateway.history(EntityId(W, A, "flour"))
        rice_b_history = gateway.history(EntityId(W, B, "rice"))
        assert rice_a_history and all(
            e["item_id"] == "rice" and e["device_id"] == A for e in rice_a_history
        )
        assert len(flour_history) == 1 and flour_history[0]["request_id"] == "f1"
        assert len(rice_b_history) == 1 and rice_b_history[0]["request_id"] == "b1"
        assert not any(e["request_id"] == "f1" for e in rice_a_history)


# --------------------------------------------------------------------------- #
# Persistence / reopen and report reconciliation
# --------------------------------------------------------------------------- #


class TestReopenAndReconciliation:
    def test_old_only_write_is_visible_in_new_ledger_after_reopen(
        self, journal_path: Path
    ) -> None:
        gw = CompatibilityGateway(
            ReconciliationLedger(journal_path), cohort=MigrationCohort.all()
        )
        gw.handle_v1(v1_payload("old-only", item="sugar", grams=750))
        gw.ledger.close()

        reopened = reopen_gateway(journal_path)
        old_rows = reopened.old_report(W)
        new_rows = reopened.new_ledger(W)
        sugar_old = next(row for row in old_rows if row["item_id"] == "sugar")
        sugar_new = next(row for row in new_rows if row["item_id"] == "sugar")
        assert Decimal(str(sugar_old["grams"])) == Decimal(750)
        assert sugar_new["quantity"] == {"amount": "0.75", "unit": "kg"}
        assert Decimal(sugar_new["canonical_grams"]) == Decimal(750)
        assert reopened.reconcile(W).consistent

    def test_new_only_write_is_visible_in_old_report_after_reopen(
        self, journal_path: Path
    ) -> None:
        gw = CompatibilityGateway(
            ReconciliationLedger(journal_path), cohort=MigrationCohort.all()
        )
        gw.handle_v2(v2_payload("new-only", item="salt", amount="0.5", unit="kg"))
        gw.ledger.close()

        reopened = reopen_gateway(journal_path)
        salt_old = next(
            row for row in reopened.old_report(W) if row["item_id"] == "salt"
        )
        salt_new = next(
            row for row in reopened.new_ledger(W) if row["item_id"] == "salt"
        )
        assert Decimal(str(salt_old["grams"])) == Decimal(500)
        assert salt_new["quantity"] == {"amount": "0.5", "unit": "kg"}
        assert reopened.reconcile(W).consistent

    def test_cleared_tombstone_and_conflict_survive_reopen(
        self, journal_path: Path
    ) -> None:
        gw = CompatibilityGateway(
            ReconciliationLedger(journal_path), cohort=MigrationCohort.all()
        )
        gw.handle_v1(v1_payload("w", item="flour", grams=500))
        gw.handle_v1(v1_payload("clr", "flour", None, revoke=True))
        gw.handle_v1(v1_payload("c1", item="oil", grams=1000))
        gw.handle_v2(v2_payload("c2", item="oil", amount="2", unit="kg"))
        gw.ledger.close()

        reopened = reopen_gateway(journal_path)
        flour = next(row for row in reopened.old_report(W) if row["item_id"] == "flour")
        assert flour["status"] == "cleared" and flour["grams"] is None
        conflicts = reopened.conflicts(warehouse_id=W)
        assert len(conflicts) == 1
        assert conflicts[0]["status"] == "open"
        assert {e["source"] for e in conflicts[0]["entries"]} == {"v1", "v2"}
        oil = next(row for row in reopened.old_report(W) if row["item_id"] == "oil")
        assert Decimal(str(oil["grams"])) == Decimal(1000)

    def test_duplicate_request_after_reopen_is_still_idempotent(
        self, journal_path: Path
    ) -> None:
        gw = CompatibilityGateway(
            ReconciliationLedger(journal_path), cohort=MigrationCohort.all()
        )
        gw.handle_v1(v1_payload("stable-id", item="rice", grams=1250))
        gw.ledger.close()

        reopened = reopen_gateway(journal_path)
        response = reopened.handle_v1(v1_payload("stable-id", item="rice", grams=1250))
        assert response["outcome"] == "duplicate"
        assert len(reopened.old_report(W)) == 1

    def test_reconcile_detects_entity_set_and_value_parity(
        self, gateway: CompatibilityGateway
    ) -> None:
        gateway.handle_v1(v1_payload("o1", item="old-only", grams=100))
        gateway.handle_v2(v2_payload("n1", item="new-only", amount="2", unit="kg"))
        gateway.handle_v1(v1_payload("both1", item="both", grams=1250))
        gateway.handle_v2(v2_payload("both2", item="both", amount="1.25", unit="kg"))

        report = gateway.reconcile(W)
        assert report.consistent
        matched_items = {item for pair in report.matched for item in [pair["key"][2]]}
        assert matched_items == {"old-only", "new-only", "both"}

    def test_cohort_fast_path_keeps_non_migrating_requests_legacy(
        self, tmp_path: Path
    ) -> None:
        ledger = ReconciliationLedger(tmp_path / "cohort.jsonl")
        gateway = CompatibilityGateway(
            ledger, cohort=MigrationCohort(warehouses=frozenset({"wh-migrating"}))
        )
        # Outside cohort: legacy path, no ledger state.
        fast_response = gateway.handle_v1(
            v1_payload("fast", warehouse="wh-other", grams=42)
        )
        assert fast_response["path"] == "legacy"
        assert ledger.states() == []
        assert gateway.legacy.records[("wh-other", A, "rice", "weight")]["grams"] == 42
        # Inside cohort: full reconciliation.
        migrating = gateway.handle_v1(
            v1_payload("slow", warehouse="wh-migrating", grams=7)
        )
        assert migrating["outcome"] == "created"
        assert len(ledger.states(warehouse="wh-migrating")) == 1


# --------------------------------------------------------------------------- #
# Rollback
# --------------------------------------------------------------------------- #


class TestRollback:
    def test_rollback_payloads_emit_explicit_clears(
        self, gateway: CompatibilityGateway
    ) -> None:
        gateway.handle_v1(v1_payload("w1", item="rice", grams=1250))
        gateway.handle_v1(v1_payload("w2", item="flour", grams=500))
        gateway.handle_v1(v1_payload("clr", "flour", None, revoke=True))

        payloads = gateway.rollback_v1_requests(W)
        by_item = {payload["item_id"]: payload for payload in payloads}
        assert set(by_item) == {"rice", "flour"}
        assert by_item["rice"]["grams"] == 1250
        assert by_item["flour"]["grams"] is None
        assert by_item["flour"]["revoke"] is True
        # The bug class: no stateful entity may export a missing grams field.
        assert all("grams" in payload for payload in payloads)

    def test_rollback_replay_into_fresh_old_system_matches(
        self, gateway: CompatibilityGateway, tmp_path: Path
    ) -> None:
        gateway.handle_v1(v1_payload("r1", "rice", 1250))
        gateway.handle_v2(v2_payload("r2", "salt", "0.5", "kg"))
        gateway.handle_v1(v1_payload("f1", "flour", 500))
        gateway.handle_v1(v1_payload("fclr", "flour", None, revoke=True))
        gateway.handle_v1(v1_payload("b1", "rice", 2000, device=B))

        target = CompatibilityGateway(
            ReconciliationLedger(tmp_path / "rollback.jsonl"),
            cohort=MigrationCohort.all(),
        )
        results = gateway.replay_rollback(target, W)
        assert len(results) == 4  # rice-A, salt, flour-clear, rice-B
        assert all(result["outcome"] in {"created", "revoked"} for result in results)

        source_sig = sorted(
            (r["device_id"], r["item_id"], r["status"], str(r["grams"]))
            for r in gateway.old_report(W)
        )
        target_sig = sorted(
            (r["device_id"], r["item_id"], r["status"], str(r["grams"]))
            for r in target.old_report(W)
        )
        assert source_sig == target_sig
        assert target.reconcile(W).consistent

        flour_target = next(r for r in target.old_report(W) if r["item_id"] == "flour")
        assert flour_target["status"] == "cleared" and flour_target["grams"] is None

    def test_rollback_replay_is_idempotent_on_resubmission(
        self, gateway: CompatibilityGateway, tmp_path: Path
    ) -> None:
        gateway.handle_v1(v1_payload("r1", "rice", 1250))
        target = CompatibilityGateway(
            ReconciliationLedger(tmp_path / "rb2.jsonl"), cohort=MigrationCohort.all()
        )
        first = gateway.replay_rollback(target, W)
        second = gateway.replay_rollback(target, W)
        assert all(r["outcome"] == "duplicate" for r in second)
        assert len(target.old_report(W)) == len(first) == 1

    def test_omitted_field_rollback_cannot_resurrect_clear_in_target(
        self, tmp_path: Path
    ) -> None:
        source = CompatibilityGateway(
            ReconciliationLedger(tmp_path / "src.jsonl"), cohort=MigrationCohort.all()
        )
        source.handle_v1(v1_payload("f1", "flour", 500))
        source.handle_v1(v1_payload("fclr", "flour", None, revoke=True))
        target = CompatibilityGateway(
            ReconciliationLedger(tmp_path / "dst.jsonl"), cohort=MigrationCohort.all()
        )
        source.replay_rollback(target, W)

        # Simulate the faulty rollback generator dropping the quantity field.
        target.handle_v1(
            {
                "request_id": "bad-omit",
                "warehouse_id": W,
                "device_id": A,
                "item_id": "flour",
            }
        )
        flour = next(r for r in target.old_report(W) if r["item_id"] == "flour")
        assert flour["status"] == "cleared" and flour["grams"] is None


# --------------------------------------------------------------------------- #
# Streaming backfill and memory-bounded retries
# --------------------------------------------------------------------------- #


class TestBackfill:
    def _records(self, count: int) -> list[OldRecord]:
        return [
            OldRecord(
                id=index + 1,
                warehouse_id=W,
                device_id=A if index % 2 == 0 else B,
                item_id=f"item-{index % 20}",
                grams=1000 + index,
            )
            for index in range(count)
        ]

    def test_list_source_backfill_with_injected_retries(self) -> None:
        records = self._records(500)
        ledger = ReconciliationLedger()
        runner = BackfillRunner(
            ListOldSource(records),
            LedgerBackfillSink(ledger),
            batch_size=64,
            failure_policy=lambda batch, attempt: (
                attempt == 1 and batch.cursor.batch_no % 3 == 0
            ),
        )
        report = runner.run()
        assert report.succeeded
        assert report.applied_records == 500
        assert report.retried_batches > 0
        assert ledger.states(warehouse=W)  # populated

    def test_sqlite_source_keyset_scan_and_retry(self, tmp_path: Path) -> None:
        records = self._records(3000)
        source = SqliteOldSource.create_and_populate(tmp_path / "old.sqlite", records)
        assert source.count() == 3000
        ledger = ReconciliationLedger(tmp_path / "backfill.jsonl")
        runner = BackfillRunner(
            source,
            LedgerBackfillSink(ledger),
            batch_size=128,
            failure_policy=lambda batch, attempt: (
                attempt == 1 and batch.cursor.batch_no % 5 == 0
            ),
        )
        report = runner.run()
        source.close()
        assert report.succeeded
        assert report.applied_records == 3000
        assert report.retried_batches > 0
        gateway = CompatibilityGateway(ledger, cohort=MigrationCohort.all())
        assert gateway.reconcile(W).consistent

    def test_permanently_failing_batch_is_reported_not_buffered(self) -> None:
        records = self._records(128)
        runner = BackfillRunner(
            ListOldSource(records),
            lambda batch: None,
            batch_size=32,
            max_attempts=2,
            failure_policy=lambda batch, attempt: batch.cursor.batch_no == 1,
        )
        report = runner.run()
        assert not report.succeeded
        assert len(report.failed_cursors) == 1
        # Retry queue only ever holds cursor tokens, never row payloads.
        assert report.max_retry_queue <= report.batches_seen

    def test_retry_extra_peak_under_64_mib(self, tmp_path: Path) -> None:
        memory = measure_retry_memory(
            record_count=20_000,
            batch_size=128,
            fail_every=3,
            sqlite_path=tmp_path / "retry-memory.sqlite",
        )
        assert memory.retried_batches > 0
        assert memory.traced_peak_bytes < RETRY_EXTRA_PEAK_LIMIT_BYTES
        assert memory.traced_peak_bytes < 32 * MIB  # implementation margin

    def test_old_request_p95_overhead_within_20_percent(self) -> None:
        latency = measure_old_request_overhead(iterations=4_000, warmup=400)
        assert latency.within_budget, (
            f"p95 ratio {latency.p95_ratio:.3f} exceeds 1.20: "
            f"baseline={latency.baseline_p95_ns}ns gateway={latency.gateway_p95_ns}ns"
        )


# --------------------------------------------------------------------------- #
# Whole-narrative acceptance + shipped CLI
# --------------------------------------------------------------------------- #


class TestAcceptanceDeliverable:
    def test_run_acceptance_narrative_all_functional_checks_pass(
        self, tmp_path: Path
    ) -> None:
        report = run_acceptance(tmp_path, run_performance=False)
        failures = report.failed_checks()
        assert report.ok, "failed checks:\n" + "\n".join(
            f"- {check.name}: {check.detail}" for check in failures
        )
        assert len(report.checks) >= 25
        assert report.reconcile_main is not None and report.reconcile_main["consistent"]
        assert (
            report.reconcile_rollback is not None
            and report.reconcile_rollback["consistent"]
        )
        assert (
            report.backfill_report is not None and report.backfill_report["succeeded"]
        )

    def test_acceptance_cli_script_exits_zero(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        script = repo_root / "examples" / "migration_acceptance.py"
        env = {**os.environ, "PYTHONPATH": str(repo_root / "src")}
        result = subprocess.run(
            [sys.executable, str(script)],
            capture_output=True,
            text=True,
            timeout=240,
            check=False,
            env=env,
        )
        assert result.returncode == 0, result.stderr[-4000:] + result.stdout[-4000:]
        assert "ACCEPTANCE VERIFIED" in result.stdout
        assert "29/29 checks passed" in result.stdout

    def test_package_public_api_surface(self) -> None:
        for name in [
            "Quantity",
            "Unit",
            "CompatibilityGateway",
            "ReconciliationLedger",
            "BackfillRunner",
            "SqliteOldSource",
            "run_acceptance",
            "measure_old_request_overhead",
            "measure_retry_memory",
        ]:
            assert hasattr(migration_package, name), name
        # The schemas are real marshmallow schemas.
        assert isinstance(OldRequestSchema(), Schema)
        assert isinstance(NewRequestSchema(), Schema)
