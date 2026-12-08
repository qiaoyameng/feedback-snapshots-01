"""Tests for the order partial-update subsystem built on real Marshmallow.

These tests exercise the public package API end to end (engine + service +
persistence + in-process scenario runner).  They also run under the sandboxed
environment used to develop this task because they do not open sockets.
"""

from __future__ import annotations

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from order_api.keypaths import (  # noqa: E402
    ApprovalError,
    KeyTree,
    load_patch,
    resolve_approval_paths,
)
from order_api.scenario import DispatchTransport, ScenarioRunner  # noqa: E402
from order_api.schemas import (  # noqa: E402
    LegacyOrderPatchSchema,
    OrderSchema,
    seed_orders,
)
from order_api.server import build_application  # noqa: E402
from order_api.service import OrderUpdateService  # noqa: E402
from order_api.store import OrderStore  # noqa: E402


@pytest.fixture
def store(tmp_path: Path) -> OrderStore:
    order_store = OrderStore(tmp_path / "orders.json")
    for order_key, order in seed_orders().items():
        order_store.seed(order_key, order)
    return order_store


@pytest.fixture
def service(store: OrderStore) -> OrderUpdateService:
    return OrderUpdateService(store)


class TestKeyTreeResolution:
    def test_new_dotted_path_resolves_through_list_slot(self):
        tree = KeyTree(OrderSchema())
        resolved = tree.resolve("items.0.sku")
        assert resolved is not None
        assert resolved.kind == "scalar"
        assert resolved.path == ("items", 0, "sku")
        assert resolved.slot == 0

    def test_nested_path_without_index(self):
        tree = KeyTree(OrderSchema())
        resolved = tree.resolve("customer")
        assert resolved is not None
        assert resolved.kind == "literal"
        assert resolved.path == ("customer",)

    def test_legacy_dotted_literal_is_exact_field_name(self):
        tree = KeyTree(LegacyOrderPatchSchema())
        resolved = tree.resolve("items.0.sku")
        assert resolved is not None
        # Exact data_key match wins: the dot is part of the field name.
        assert resolved.kind == "literal"
        assert resolved.path == ("items.0.sku",)
        assert resolved.field is not None
        assert resolved.field.data_key == "items.0.sku"

    def test_unknown_and_bad_index_return_none(self):
        tree = KeyTree(OrderSchema())
        assert tree.resolve("does.not.exist") is None
        assert tree.resolve("items.bogus.sku") is None
        assert tree.resolve("items.0") is not None  # whole slot object


class TestExactApprovalScope:
    def test_approved_missing_cell_excused_only_that_cell(self):
        load = load_patch(
            OrderSchema(),
            {"items.0.qty": 1},
            approved={("items", 0, "sku")},
        )
        keys = {error.key for error in load.errors}
        assert not load.ok
        # sku was approved; the other required cell unit_price was not.
        assert "items.0.unit_price" in keys
        assert "items.0.sku" not in keys

    def test_sparse_slot_with_exact_approval_succeeds(self):
        load = load_patch(
            OrderSchema(),
            {"items.0.qty": 11, "items.0.unit_price": "12.50"},
            approved={("items", 0, "sku")},
        )
        assert load.ok, [e.to_dict() for e in load.errors]
        update_paths = {path for path, _value in load.updates}
        assert ("items", 0, "qty") in update_paths
        assert ("items", 0, "unit_price") in update_paths
        assert ("items", 0, "sku") not in update_paths

    def test_unapproved_missing_cell_reports_original_key_and_slot(self):
        load = load_patch(
            OrderSchema(),
            {"items.0.qty": 22, "items.0.unit_price": "18.00"},
            approved=set(),
        )
        assert not load.ok
        error = next(error for error in load.errors if error.key == "items.0.sku")
        assert error.slot == 0
        assert error.path == ["items", 0, "sku"]
        assert error.code == "required"
        assert any("required" in message.lower() for message in error.messages)

    def test_approval_does_not_excuse_present_bad_value(self):
        load = load_patch(
            OrderSchema(),
            {
                "items.0.sku": "SKU",
                "items.0.qty": "not-an-int",
                "items.0.unit_price": "1.00",
            },
            approved={("items", 0, "qty")},
        )
        assert not load.ok
        error = next(error for error in load.errors if error.key == "items.0.qty")
        assert error.slot == 0
        assert any("integer" in message.lower() for message in error.messages)

    def test_explicit_null_on_non_nullable_cell_is_rejected(self):
        load = load_patch(
            OrderSchema(),
            {"items.0.sku": None, "items.0.qty": 1, "items.0.unit_price": "1.00"},
        )
        error = next(error for error in load.errors if error.key == "items.0.sku")
        assert error.code == "null"

    def test_explicit_null_on_nullable_cell_is_applied(self):
        load = load_patch(
            OrderSchema(),
            {
                "items.0.sku": "S",
                "items.0.qty": 1,
                "items.0.unit_price": "1.00",
                "items.0.note": None,
            },
        )
        assert load.ok, [e.to_dict() for e in load.errors]
        note_update = next(
            value for path, value in load.updates if path == ("items", 0, "note")
        )
        assert note_update is None

    def test_unknown_dotted_key_is_reported_with_original_spelling(self):
        load = load_patch(OrderSchema(), {"items.0.bogus": 1})
        error = next(error for error in load.errors if error.code == "unknown_field")
        assert error.key == "items.0.bogus"
        assert error.slot == 0

    def test_invalid_grant_slot_raises_structured_error(self):
        tree = KeyTree(OrderSchema())
        with pytest.raises(ApprovalError) as exc_info:
            resolve_approval_paths(tree, ["items.99.nope"])
        assert exc_info.value.errors[0].key == "items.99.nope"

    def test_schema_declarations_are_never_mutated(self):
        schema = OrderSchema()
        for _ in range(50):
            load_patch(schema, {"items.0.qty": 1}, approved={("items", 0, "sku")})
        items_field = schema.fields["items"]
        assert items_field.required is True
        inner_schema = items_field.inner.schema
        assert inner_schema.fields["sku"].required is True
        assert inner_schema.fields["qty"].required is True
        # A fresh strict load still enforces required cells.
        strict = load_patch(OrderSchema(), {"items": [{"qty": 1}]})
        assert any(error.key == "items.0.sku" for error in strict.errors)

    def test_shared_schema_thread_safe_under_concurrent_loads(self):
        schema = OrderSchema()
        payloads = [
            (
                {"items.0.qty": i % 9 + 1, "items.0.unit_price": "1.00"},
                {("items", 0, "sku")},
            )
            for i in range(200)
        ]

        def worker(offset: int) -> int:
            failures = 0
            for index in range(50):
                payload, approved = payloads[(offset + index) % len(payloads)]
                load = load_patch(schema, payload, approved)
                if not load.ok:
                    failures += 1
            return failures

        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(worker, range(8)))
        assert sum(results) == 0


class TestServiceFlows:
    def _grant(
        self,
        service: OrderUpdateService,
        order_key: str,
        slots: list[str],
        convention: str = "v2",
    ) -> str:
        receipt = service.issue_grant(
            order_key, {"slots": slots}, convention=convention
        )
        assert receipt["status"] == 201, receipt
        return receipt["grant"]["token"]

    def test_v2_approved_update_merges_only_exact_cells(
        self, service: OrderUpdateService
    ):
        token = self._grant(service, "ORD-A", ["items.0.sku"])
        receipt = service.submit_v2(
            "ORD-A",
            {"items.0.qty": 11, "items.0.unit_price": "12.50"},
            grant_token=token,
            idempotency_key="key-a-1",
        )
        assert receipt["status"] == 200, receipt
        assert receipt["revision"] == 2
        assert receipt["ok"] is True
        dispositions = {item["key"]: item for item in receipt["dispositions"]}
        assert dispositions["items.0.sku"]["state"] == "absent_approved"
        assert dispositions["items.0.qty"]["value"] == 11

        order = service.store.get_order("ORD-A")
        slot0 = order["items"][0]
        assert slot0["sku"] == "SKU-A0"  # approved-but-absent kept from storage
        assert slot0["qty"] == 11
        assert slot0["unit_price"] == "12.50"
        assert slot0["note"] == "first"  # unrelated cell untouched

    def test_sequential_retry_replays_and_does_not_double_apply(
        self, service: OrderUpdateService
    ):
        token = self._grant(service, "ORD-A", ["items.0.sku"])
        body = {"items.0.qty": 11, "items.0.unit_price": "12.50"}
        first = service.submit_v2(
            "ORD-A", body, grant_token=token, idempotency_key="same-key"
        )
        retry = service.submit_v2(
            "ORD-A", body, grant_token=token, idempotency_key="same-key"
        )
        assert first["revision"] == 2
        assert retry["idempotent_replay"] is True
        assert retry["revision"] == 2
        assert service.store.get_record("ORD-A")["revision"] == 2

    def test_concurrent_retry_commits_once(self, service: OrderUpdateService):
        token = self._grant(service, "ORD-A", ["items.1.sku"])
        body = {"items.1.qty": 42, "items.1.unit_price": "6.60"}
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [
                executor.submit(
                    service.submit_v2,
                    "ORD-A",
                    body,
                    grant_token=token,
                    idempotency_key="conc-retry",
                    delay=0.3,
                )
                for _ in range(2)
            ]
            receipts = [future.result(timeout=15) for future in futures]
        assert {receipt["status"] for receipt in receipts} == {200}
        assert sum(1 for receipt in receipts if receipt.get("idempotent_replay")) == 1
        assert all(receipt["revision"] == 2 for receipt in receipts)
        record = service.store.get_record("ORD-A")
        assert record["revision"] == 2
        assert record["order"]["items"][1]["qty"] == 42
        assert record["order"]["items"][1]["sku"] == "SKU-A1"

    def test_interleaved_unapproved_order_is_rejected_and_untouched(
        self, service: OrderUpdateService
    ):
        token = self._grant(service, "ORD-A", ["items.1.sku"])
        with ThreadPoolExecutor(max_workers=2) as executor:
            a_future = executor.submit(
                service.submit_v2,
                "ORD-A",
                {"items.1.qty": 42, "items.1.unit_price": "6.60"},
                grant_token=token,
                idempotency_key="iso-a",
                delay=0.2,
            )
            b_future = executor.submit(
                service.submit_v2,
                "ORD-B",
                {"items.0.qty": 99, "items.0.unit_price": "18.00"},
                idempotency_key="iso-b",
            )
            receipt_a = a_future.result(timeout=15)
            receipt_b = b_future.result(timeout=15)
        assert receipt_a["status"] == 200
        assert receipt_b["status"] == 422
        errors = {error["key"]: error for error in receipt_b["errors"]}
        assert errors["items.0.sku"]["slot"] == 0
        record_b = service.store.get_record("ORD-B")
        assert record_b["revision"] == 1
        assert record_b["order"]["items"][0]["qty"] == 4

    def test_failed_validation_leaves_original_order_reopenable(
        self, service: OrderUpdateService
    ):
        bad = {
            "items.0.sku": "SKU-B0",
            "items.0.qty": "bad",
            "items.0.unit_price": "10.00",
        }
        failed = service.submit_v2("ORD-B", bad, idempotency_key="bad-1")
        assert failed["status"] == 422
        assert service.store.get_record("ORD-B")["revision"] == 1
        reopened = service.reopen("ORD-B")
        assert reopened["status"] == 200
        fixed = service.submit_v2(
            "ORD-B",
            {"items.0.sku": "SKU-B0", "items.0.qty": 22, "items.0.unit_price": "18.00"},
            idempotency_key="fixed-1",
        )
        assert fixed["status"] == 200, fixed
        assert service.store.get_record("ORD-B")["revision"] == 2

    def test_injected_late_commit_failure_rolls_back(self, service: OrderUpdateService):
        receipt = service.submit_v2(
            "ORD-B",
            {"items.0.sku": "SKU-B0", "items.0.qty": 5, "items.0.unit_price": "1.00"},
            idempotency_key="fault-1",
            fault="late_commit",
        )
        assert receipt["status"] == 500
        assert service.store.get_record("ORD-B")["revision"] == 1
        recovery = service.submit_v2(
            "ORD-B",
            {"items.0.sku": "SKU-B0", "items.0.qty": 6, "items.0.unit_price": "1.00"},
            idempotency_key="recovery-1",
        )
        assert recovery["status"] == 200
        assert service.store.get_record("ORD-B")["revision"] == 2

    def test_legacy_v1_literal_dotted_client_end_to_end(
        self, service: OrderUpdateService
    ):
        token = self._grant(service, "ORD-C", ["items.1.sku"], convention="v1")
        receipt = service.submit_v1(
            "ORD-C",
            {"items.1.qty": 33, "items.1.unit_price": "4.25"},
            grant_token=token,
            idempotency_key="legacy-1",
        )
        assert receipt["status"] == 200, receipt
        assert receipt["revision"] == 2
        order_c = service.store.get_order("ORD-C")
        slot1 = order_c["items"][1]
        assert slot1["sku"] == "SKU-C1"  # literal approved field absent -> kept
        assert slot1["qty"] == 33
        assert slot1["unit_price"] == "4.25"
        error_paths = [item["path"] for item in receipt.get("dispositions", [])]
        assert any(path == ["items", 1, "sku"] for path in error_paths)

    def test_internal_name_entry_still_works(self, service: OrderUpdateService):
        receipt = service.submit_internal("ORD-A", {"customer": "Internal Name Co"})
        assert receipt["status"] == 200, receipt
        assert receipt["via"] == "internal"
        assert service.store.get_order("ORD-A")["customer"] == "Internal Name Co"

    def test_grant_token_is_bound_to_order_and_protocol(
        self, service: OrderUpdateService
    ):
        token_a = self._grant(service, "ORD-A", ["items.0.sku"])
        cross = service.submit_v2(
            "ORD-B",
            {"items.0.qty": 1},
            grant_token=token_a,
            idempotency_key="cross-grant",
        )
        assert cross["status"] == 403
        token_c_v1 = self._grant(service, "ORD-C", ["items.0.sku"], convention="v1")
        wrong_protocol = service.submit_v2(
            "ORD-C",
            {"items.0.qty": 1},
            grant_token=token_c_v1,
            idempotency_key="proto",
        )
        assert wrong_protocol["status"] == 403

    def test_idempotency_key_reuse_with_different_body_conflicts(
        self, service: OrderUpdateService
    ):
        service.submit_v2("ORD-A", {"customer": "One"}, idempotency_key="k")
        conflict = service.submit_v2("ORD-A", {"customer": "Two"}, idempotency_key="k")
        assert conflict["status"] == 409

    def test_atomic_json_file_is_reloadable(self, tmp_path: Path):
        path = tmp_path / "nested" / "orders.json"
        store_one = OrderStore(path)
        store_one.seed("ORD-A", seed_orders()["ORD-A"])
        store_two = OrderStore(path)
        assert store_two.has("ORD-A")
        assert store_two.get_order("ORD-A")["customer"] == "Acme Traders"
        assert (
            json.loads(path.read_text(encoding="utf-8"))["orders"]["ORD-A"]["revision"]
            == 1
        )

    def test_concurrent_distinct_updates_no_lost_commits(
        self, service: OrderUpdateService
    ):
        def update(index: int) -> int:
            receipt = service.submit_v2(
                "ORD-A",
                {"customer": f"Concurrent {index:02d}"},
                idempotency_key=f"conc-distinct-{index}",
            )
            return receipt["status"]

        with ThreadPoolExecutor(max_workers=16) as executor:
            statuses = list(executor.map(update, range(32)))
        assert all(status == 200 for status in statuses)
        record = service.store.get_record("ORD-A")
        assert record["revision"] == 33  # seed revision 1 + 32 commits
        assert record["order"]["customer"].startswith("Concurrent ")


class TestFullScenarioRunner:
    def test_dispatch_scenario_all_checks_pass(self, tmp_path: Path):
        app = build_application(str(tmp_path / "state"))
        runner = ScenarioRunner(
            DispatchTransport(app),
            persist_path=tmp_path / "state" / "orders.json",
            verbose=False,
        )
        report = runner.run()
        assert report["ok"], json.dumps(
            [check for check in report["checks"] if not check["passed"]],
            ensure_ascii=False,
            indent=2,
        )
        assert report["total_checks"] >= 60
