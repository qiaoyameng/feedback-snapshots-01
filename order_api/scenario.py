"""End-to-end scenario runner shared by the real-HTTP verification script and
the in-process transport used by tests/sandboxes.

The runner drives the same routing/application code in both cases:

* :class:`HttpTransport` sends real TCP requests to a running
  :class:`~order_api.server.ThreadingHTTPServer`;
* :class:`DispatchTransport` calls :meth:`Application.dispatch` directly,
  which is useful inside sandboxes that forbid loopback sockets and in unit
  tests.

The scripted acts cover, on one shared instance:

1. new-client dotted-path patch with an exact approval (normal + retry);
2. legacy-client literal dotted-field patch with an approval (normal + retry);
3. a slow late validation failure with correct external-key/slot receipts and
   reopen + corrected resubmission;
4. a concurrent retry of one slow approved order (exactly one commit);
5. an interleaved unapproved order that must be rejected and never mutated;
6. absent / explicit-empty / bad-value tri-state handling;
7. the old internal-name Marshmallow entry;
8. a concurrent soak on a dedicated order.

At the end the actual persisted order documents are compared with the
scripted expected documents (including the JSON file on disk when a path is
provided).
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .schemas import seed_orders


@dataclass
class Response:
    status: int
    data: Any
    text: str


class Transport:
    def request(
        self,
        method: str,
        path: str,
        body: Any = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> Response:  # pragma: no cover - interface
        raise NotImplementedError


class DispatchTransport(Transport):
    """In-process transport over :meth:`Application.dispatch`."""

    def __init__(self, app: Any):
        self.app = app

    def request(self, method, path, body=None, headers=None, timeout=None) -> Response:
        raw_body = (
            json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")
            if body is not None
            else b""
        )
        status, _response_headers, payload = self.app.dispatch(
            method, path, headers or {}, raw_body
        )
        text = payload.decode("utf-8")
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = None
        return Response(status=status, data=data, text=text)


class HttpTransport(Transport):
    """Real local HTTP transport using only the stdlib."""

    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")

    def request(self, method, path, body=None, headers=None, timeout=None) -> Response:
        url = f"{self.base_url}{path}"
        data = None
        request_headers = dict(headers or {})
        if body is not None:
            data = json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")
            request_headers.setdefault(
                "Content-Type", "application/json; charset=utf-8"
            )
        request = urllib.request.Request(
            url, data=data, headers=request_headers, method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                text = response.read().decode("utf-8")
                status = response.status
        except urllib.error.HTTPError as error:
            text = error.read().decode("utf-8", errors="replace")
            status = error.code
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None
        return Response(status=status, data=parsed, text=text)


@dataclass
class Check:
    name: str
    passed: bool
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "passed": self.passed, "detail": self.detail}


class ScenarioRunner:
    def __init__(
        self,
        transport: Transport,
        *,
        persist_path: str | Path | None = None,
        verbose: bool = True,
    ):
        self.transport = transport
        self.persist_path = Path(persist_path) if persist_path else None
        self.verbose = verbose
        self.checks: list[Check] = []
        self.acts: list[dict[str, Any]] = []
        self.expected_orders: dict[str, dict[str, Any]] = {}
        self.expected_revision: dict[str, int] = {}

    # -- plumbing --------------------------------------------------------

    def check(self, name: str, condition: bool, detail: str = "") -> bool:
        check = Check(name, bool(condition), detail)
        self.checks.append(check)
        if self.verbose:
            mark = "PASS" if condition else "FAIL"
            print(
                f"  [{mark}] {name}"
                + (f" -- {detail}" if detail and not condition else "")
            )
        return bool(condition)

    def act(self, name: str, func: Callable[[], Any]) -> Any:
        started = time.perf_counter()
        try:
            result = func()
        except Exception as exc:
            self.acts.append({"name": name, "ok": False, "error": repr(exc)})
            self.check(name, False, repr(exc))
            raise
        elapsed = time.perf_counter() - started
        self.acts.append({"name": name, "ok": True, "elapsed_s": round(elapsed, 4)})
        return result

    def request(self, method: str, path: str, **kwargs: Any) -> Response:
        return self.transport.request(method, path, **kwargs)

    def parallel(self, calls: list[dict[str, Any]]) -> list[Response]:
        with ThreadPoolExecutor(max_workers=max(1, len(calls))) as executor:
            futures = [
                executor.submit(self.transport.request, **call) for call in calls
            ]
            return [future.result() for future in futures]

    @staticmethod
    def grant_header(token: str) -> dict[str, str]:
        return {"X-Approval-Grant": token}

    def grant(self, convention: str, order_key: str, slots: list[str]) -> str:
        path = f"/api/{convention}/orders/{order_key}/approvals"
        response = self.request("POST", path, body={"slots": slots})
        if response.status != 201 or not response.data or not response.data.get("ok"):
            raise AssertionError(
                f"grant failed for {order_key} {slots}: {response.status} {response.text}"
            )
        return response.data["grant"]["token"]

    def patch(
        self,
        convention: str,
        order_key: str,
        body: dict[str, Any],
        *,
        grant_token: str | None = None,
        idempotency_key: str | None = None,
        delay: float = 0.0,
        fault: str | None = None,
    ) -> Response:
        headers: dict[str, str] = {}
        if grant_token:
            headers["X-Approval-Grant"] = grant_token
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        if delay:
            headers["X-Scenario-Delay"] = str(delay)
        if fault:
            headers["X-Scenario-Fault"] = fault
        path = f"/api/{convention}/orders/{order_key}/patches"
        return self.request("POST", path, body=body, headers=headers)

    def dispositions_by_path(
        self, receipt: dict[str, Any]
    ) -> dict[str, dict[str, Any]]:
        return {item["key"]: item for item in receipt.get("dispositions", [])}

    def errors_by_key(self, receipt: dict[str, Any]) -> dict[str, dict[str, Any]]:
        return {error["key"]: error for error in receipt.get("errors", [])}

    # -- main flow -------------------------------------------------------

    def run(self) -> dict[str, Any]:
        self._ensure_seed()
        self._act_new_client_normal_and_retry()
        self._act_legacy_client_normal_and_retry()
        self._act_late_failure_reopen_and_fix()
        self._act_concurrent_retry_and_cross_order_isolation()
        self._act_tri_state_and_reopen()
        self._act_internal_entry()
        self._act_concurrency_soak()
        self._compare_persisted()
        return self.report()

    def report(self) -> dict[str, Any]:
        passed = sum(1 for check in self.checks if check.passed)
        return {
            "ok": all(check.passed for check in self.checks),
            "passed_checks": passed,
            "total_checks": len(self.checks),
            "checks": [check.to_dict() for check in self.checks],
            "expected_orders": self.expected_orders,
            "expected_revisions": self.expected_revision,
            "acts": self.acts,
        }

    # -- acts ------------------------------------------------------------

    def _ensure_seed(self) -> None:
        def _seed() -> None:
            listing = self.request("GET", "/orders")
            existing = (
                set(listing.data.get("orders", {}).keys()) if listing.data else set()
            )
            for order_key, order in seed_orders().items():
                self.expected_orders[order_key] = json.loads(json.dumps(order))
                self.expected_revision[order_key] = 1
                if order_key not in existing:
                    response = self.request("POST", "/orders", body=order)
                    self.check(
                        f"seed {order_key} accepted via real load",
                        response.status == 201
                        and response.data
                        and response.data.get("ok"),
                        f"status={response.status} body={response.text[:300]}",
                    )

        self.act("seed orders through POST /orders", _seed)

    def _act_new_client_normal_and_retry(self) -> None:
        def _run() -> None:
            token = self.grant("v2", "ORD-A", ["items.0.sku"])
            body = {"items.0.qty": 11, "items.0.unit_price": "12.50"}
            first = self.patch(
                "v2", "ORD-A", body, grant_token=token, idempotency_key="idem-a-new-1"
            )
            self.check(
                "new client dotted patch approved",
                first.status == 200 and first.data["ok"],
                f"status={first.status} {first.text[:400]}",
            )
            receipt = first.data or {}
            dispositions = self.dispositions_by_path(receipt)
            self.check(
                "approved missing cell recorded absent_approved",
                dispositions.get("items.0.sku", {}).get("state") == "absent_approved",
                json.dumps(dispositions, ensure_ascii=False),
            )
            self.check(
                "present cell applied with typed value",
                dispositions.get("items.0.qty", {}).get("state") == "applied"
                and dispositions["items.0.qty"]["value"] == 11,
            )
            self.check(
                "price applied as JSON-safe string",
                dispositions.get("items.0.unit_price", {}).get("value") == "12.50",
            )
            self.check(
                "revision incremented to 2",
                receipt.get("revision") == 2,
                str(receipt.get("revision")),
            )

            expected_slot0 = self.expected_orders["ORD-A"]["items"][0]
            expected_slot0["qty"] = 11
            expected_slot0["unit_price"] = "12.50"
            self.expected_revision["ORD-A"] = 2

            retry = self.patch(
                "v2", "ORD-A", body, grant_token=token, idempotency_key="idem-a-new-1"
            )
            self.check(
                "new client retry replays receipt",
                retry.status == 200
                and retry.data.get("idempotent_replay") is True
                and retry.data.get("revision") == 2,
                retry.text[:300],
            )
            fetched = self.request("GET", "/orders/ORD-A")
            actual = fetched.data["order"]["items"][0]
            self.check(
                "retry did not double-apply",
                actual == expected_slot0,
                json.dumps(actual, ensure_ascii=False),
            )

        self.act("new client normal submission + retry", _run)

    def _act_legacy_client_normal_and_retry(self) -> None:
        def _run() -> None:
            token = self.grant("v1", "ORD-C", ["items.1.sku"])
            body = {"items.1.qty": 33, "items.1.unit_price": "4.25"}
            first = self.patch(
                "v1",
                "ORD-C",
                body,
                grant_token=token,
                idempotency_key="idem-c-legacy-1",
            )
            self.check(
                "legacy literal dotted patch accepted",
                first.status == 200 and first.data["ok"],
                f"{first.status} {first.text[:400]}",
            )
            receipt = first.data or {}
            dispositions = self.dispositions_by_path(receipt)
            self.check(
                "legacy approved literal field recorded",
                dispositions.get("items.1.sku", {}).get("state") == "absent_approved",
                json.dumps(dispositions, ensure_ascii=False),
            )
            self.check(
                "legacy qty landed in nested slot 1",
                dispositions.get("items.1.qty", {}).get("value") == 33,
            )
            self.check(
                "legacy revision incremented to 2",
                receipt.get("revision") == 2,
                str(receipt.get("revision")),
            )

            expected_slot1 = self.expected_orders["ORD-C"]["items"][1]
            self.check(
                "legacy kept approved-but-absent sku from stored order",
                expected_slot1["sku"] == "SKU-C1",
            )
            expected_slot1["qty"] = 33
            expected_slot1["unit_price"] = "4.25"
            self.expected_revision["ORD-C"] = 2

            retry = self.patch(
                "v1",
                "ORD-C",
                body,
                grant_token=token,
                idempotency_key="idem-c-legacy-1",
            )
            self.check(
                "legacy retry replays receipt",
                retry.status == 200
                and retry.data.get("idempotent_replay") is True
                and retry.data.get("revision") == 2,
                retry.text[:300],
            )
            fetched = self.request("GET", "/orders/ORD-C")
            self.check(
                "legacy persisted order matches expected",
                fetched.data["order"] == self.expected_orders["ORD-C"],
                json.dumps(fetched.data["order"], ensure_ascii=False),
            )

        self.act("legacy client literal dotted submission + retry", _run)

    def _act_late_failure_reopen_and_fix(self) -> None:
        def _run() -> None:
            bad_body = {
                "items.0.sku": "SKU-B0",
                "items.0.qty": "not-a-number",
                "items.0.unit_price": "10.00",
            }
            started = time.perf_counter()
            failed = self.patch(
                "v2", "ORD-B", bad_body, idempotency_key="idem-b-bad-late", delay=0.35
            )
            elapsed = time.perf_counter() - started
            self.check(
                "late bad request returns 422 after the slow window",
                failed.status == 422 and elapsed >= 0.30,
                f"status={failed.status} elapsed={elapsed:.2f}",
            )
            errors = self.errors_by_key(failed.data or {})
            qty_error = errors.get("items.0.qty")
            self.check(
                "error maps to original external key items.0.qty",
                qty_error is not None and qty_error.get("key") == "items.0.qty",
                json.dumps(errors, ensure_ascii=False),
            )
            self.check(
                "error carries correct array slot 0",
                qty_error is not None
                and qty_error.get("slot") == 0
                and qty_error.get("path") == ["items", 0, "qty"],
                json.dumps(qty_error, ensure_ascii=False),
            )
            self.check(
                "error message is a real Marshmallow integer message",
                qty_error is not None
                and any(
                    "integer" in message.lower() for message in qty_error["messages"]
                ),
                json.dumps(qty_error, ensure_ascii=False),
            )
            self.check(
                "receipt never exposes internal attr names",
                not any(
                    "slot_" in error.get("key", "")
                    or "quantity" in error.get("key", "")
                    for error in (failed.data or {}).get("errors", [])
                ),
                failed.text[:400],
            )

            before = self.request("GET", "/orders/ORD-B")
            self.check(
                "failed request left stored order untouched",
                before.data["order"] == seed_orders()["ORD-B"]
                and before.data["revision"] == 1,
                json.dumps(before.data, ensure_ascii=False),
            )

            reopened = self.request("POST", "/orders/ORD-B/reopen")
            self.check(
                "original stored order can be reopened",
                reopened.status == 200 and reopened.data.get("order_status") == "open",
                reopened.text[:200],
            )

            good_body = {
                "items.0.sku": "SKU-B0",
                "items.0.qty": 22,
                "items.0.unit_price": "18.00",
            }
            fixed = self.patch(
                "v2", "ORD-B", good_body, idempotency_key="idem-b-fixed-1"
            )
            self.check(
                "corrected resubmission succeeds",
                fixed.status == 200
                and fixed.data["ok"]
                and fixed.data.get("revision") == 2,
                fixed.text[:400],
            )
            expected_slot0 = self.expected_orders["ORD-B"]["items"][0]
            expected_slot0["qty"] = 22
            expected_slot0["unit_price"] = "18.00"
            self.expected_revision["ORD-B"] = 2

        self.act("late failure, exact error receipt, reopen and fix", _run)

    def _act_concurrent_retry_and_cross_order_isolation(self) -> None:
        def _run() -> None:
            token_a = self.grant("v2", "ORD-A", ["items.1.sku"])
            body_a = {"items.1.qty": 42, "items.1.unit_price": "6.60"}
            calls = [
                {
                    "method": "POST",
                    "path": "/api/v2/orders/ORD-A/patches",
                    "body": body_a,
                    "headers": {
                        "X-Approval-Grant": token_a,
                        "Idempotency-Key": "idem-a-conc-retry",
                        "X-Scenario-Delay": "0.5",
                    },
                },
                {
                    "method": "POST",
                    "path": "/api/v2/orders/ORD-A/patches",
                    "body": body_a,
                    "headers": {
                        "X-Approval-Grant": token_a,
                        "Idempotency-Key": "idem-a-conc-retry",
                        "X-Scenario-Delay": "0.5",
                    },
                },
                # Interleaved request for a DIFFERENT, unapproved order: it
                # omits items.0.sku and carries no grant.
                {
                    "method": "POST",
                    "path": "/api/v2/orders/ORD-B/patches",
                    "body": {"items.0.qty": 99, "items.0.unit_price": "18.00"},
                    "headers": {"Idempotency-Key": "idem-b-unapproved-1"},
                },
                # Shared-declaration list gift_items must stay required too.
                {
                    "method": "POST",
                    "path": "/api/v2/orders/ORD-A/patches",
                    "body": {"gift_items.0.qty": 1},
                    "headers": {"Idempotency-Key": "idem-a-gift-required-1"},
                },
            ]
            responses = self.parallel(calls)
            retry_responses = responses[:2]
            statuses = [response.status for response in retry_responses]
            self.check(
                "concurrent retry pair both succeed",
                statuses == [200, 200],
                str(statuses),
            )
            replays = [
                bool((response.data or {}).get("idempotent_replay"))
                for response in retry_responses
            ]
            self.check(
                "exactly one concurrent retry replays the in-flight receipt",
                sorted(replays) == [False, True],
                str(replays),
            )
            revisions = {
                (response.data or {}).get("revision") for response in retry_responses
            }
            self.check(
                "both retry clients see the same single new revision 3",
                revisions == {3},
                str(revisions),
            )

            expected_slot1 = self.expected_orders["ORD-A"]["items"][1]
            expected_slot1["qty"] = 42
            expected_slot1["unit_price"] = "6.60"
            self.expected_revision["ORD-A"] = 3

            persisted_a = self.request("GET", "/orders/ORD-A")
            self.check(
                "slow order A persisted exactly one applied update",
                persisted_a.data["revision"] == 3
                and persisted_a.data["order"]["items"][1] == expected_slot1,
                json.dumps(persisted_a.data, ensure_ascii=False),
            )
            # Ensure the earlier A slot0 update survived the concurrent run.
            self.check(
                "A slot0 update from normal act survived",
                persisted_a.data["order"]["items"][0]["qty"] == 11
                and persisted_a.data["order"]["items"][0]["unit_price"] == "12.50",
                json.dumps(persisted_a.data["order"]["items"][0], ensure_ascii=False),
            )

            b_response = responses[2]
            b_errors = self.errors_by_key(b_response.data or {})
            self.check(
                "unapproved order B request rejected",
                b_response.status == 422
                and "items.0.sku" in b_errors
                and b_errors["items.0.sku"].get("slot") == 0,
                f"status={b_response.status} {b_response.text[:400]}",
            )
            persisted_b = self.request("GET", "/orders/ORD-B")
            self.check(
                "unapproved order B was not updated by the interleaved retry",
                persisted_b.data["revision"] == 2
                and persisted_b.data["order"]["items"][0]["qty"] == 22
                and persisted_b.data["order"]["items"][0]["unit_price"] == "18.00",
                json.dumps(persisted_b.data, ensure_ascii=False),
            )

            gift_response = responses[3]
            gift_errors = self.errors_by_key(gift_response.data or {})
            self.check(
                "shared-declaration gift_items list stays required",
                gift_response.status == 422
                and any(key.startswith("gift_items.0.") for key in gift_errors),
                f"status={gift_response.status} {gift_response.text[:400]}",
            )
            persisted_a_again = self.request("GET", "/orders/ORD-A")
            self.check(
                "failed gift request did not change order A revision",
                persisted_a_again.data["revision"] == 3,
                str(persisted_a_again.data.get("revision")),
            )

        self.act("concurrent retry + cross-order isolation", _run)

    def _act_tri_state_and_reopen(self) -> None:
        def _run() -> None:
            order_d = {
                "order_id": "ORD-D",
                "customer": "Delta Empty States",
                "items": [
                    {
                        "sku": "SKU-D0",
                        "qty": 5,
                        "unit_price": "3.00",
                        "note": "keep-me",
                    },
                    {"sku": "SKU-D1", "qty": 2, "unit_price": "7.50", "note": None},
                ],
                "tags": ["a", "b"],
                "gift_items": [],
            }
            created = self.request("POST", "/orders", body=order_d)
            self.check(
                "ORD-D created for tri-state checks",
                created.status == 201 and created.data["ok"],
                created.text[:300],
            )
            self.expected_orders["ORD-D"] = json.loads(json.dumps(order_d))
            self.expected_revision["ORD-D"] = 1

            null_note = self.patch(
                "v2",
                "ORD-D",
                {
                    "items.0.sku": "SKU-D0",
                    "items.0.qty": 5,
                    "items.0.unit_price": "3.00",
                    "items.0.note": None,
                },
                idempotency_key="idem-d-null-note",
            )
            self.check(
                "explicit null on allow_none cell is applied as explicit_empty",
                null_note.status == 200
                and self.dispositions_by_path(null_note.data)
                .get("items.0.note", {})
                .get("state")
                == "explicit_empty"
                and self.dispositions_by_path(null_note.data)
                .get("items.0.note", {})
                .get("value")
                is None,
                null_note.text[:300],
            )
            self.expected_orders["ORD-D"]["items"][0]["note"] = None
            self.expected_revision["ORD-D"] = 2

            empty_tags = self.patch(
                "v2", "ORD-D", {"tags": []}, idempotency_key="idem-d-empty-tags"
            )
            self.check(
                "explicit empty list replaces tags",
                empty_tags.status == 200
                and self.dispositions_by_path(empty_tags.data)
                .get("tags", {})
                .get("state")
                == "explicit_empty"
                and self.dispositions_by_path(empty_tags.data)
                .get("tags", {})
                .get("value")
                == [],
                empty_tags.text[:300],
            )
            self.expected_orders["ORD-D"]["tags"] = []
            self.expected_revision["ORD-D"] = 3

            token = self.grant("v2", "ORD-D", ["items.0.sku"])
            bad_but_approved = self.patch(
                "v2",
                "ORD-D",
                {"items.0.sku": "", "items.0.qty": 1, "items.0.unit_price": "1.00"},
                grant_token=token,
                idempotency_key="idem-d-bad-approved",
            )
            bad_errors = self.errors_by_key(bad_but_approved.data or {})
            self.check(
                "approval excuses absence only; present bad value still rejected",
                bad_but_approved.status == 422 and "items.0.sku" in bad_errors,
                f"status={bad_but_approved.status} {bad_but_approved.text[:400]}",
            )
            before_bad = self.request("GET", "/orders/ORD-D")
            self.check(
                "bad-but-approved request left ORD-D at revision 3",
                before_bad.data["revision"] == 3
                and before_bad.data["order"]["items"][0]["sku"] == "SKU-D0"
                and before_bad.data["order"]["items"][0]["note"] is None
                and before_bad.data["order"]["tags"] == [],
                json.dumps(before_bad.data, ensure_ascii=False),
            )

            closed = self.request("POST", "/orders/ORD-D/close")
            self.check(
                "ORD-D can be closed",
                closed.status == 200 and closed.data.get("order_status") == "closed",
            )
            reopened = self.request("POST", "/orders/ORD-D/reopen")
            self.check(
                "ORD-D can be reopened after failure/close",
                reopened.status == 200 and reopened.data.get("order_status") == "open",
            )

            fixed = self.patch(
                "v2",
                "ORD-D",
                {
                    "items.0.sku": "SKU-D0",
                    "items.0.qty": 7,
                    "items.0.unit_price": "3.25",
                    "items.0.note": "fixed",
                },
                idempotency_key="idem-d-fixed",
            )
            self.check(
                "complete corrected slot update succeeds after reopen",
                fixed.status == 200 and fixed.data.get("revision") == 4,
                fixed.text[:300],
            )
            self.expected_orders["ORD-D"]["items"][0] = {
                "sku": "SKU-D0",
                "qty": 7,
                "unit_price": "3.25",
                "note": "fixed",
            }
            self.expected_revision["ORD-D"] = 4

        self.act("tri-state handling and reopen lifecycle", _run)

    def _act_internal_entry(self) -> None:
        def _run() -> None:
            response = self.request(
                "POST",
                "/internal/orders/ORD-A/patch",
                body={"customer": "Acme Traders via Internal"},
                headers={"Idempotency-Key": "idem-internal-a-1"},
            )
            self.check(
                "old internal-name entry still loads via Marshmallow partial",
                response.status == 200
                and response.data.get("ok")
                and response.data.get("via") == "internal"
                and response.data["order"]["customer"] == "Acme Traders via Internal",
                response.text[:300],
            )
            self.expected_orders["ORD-A"]["customer"] = "Acme Traders via Internal"
            self.expected_revision["ORD-A"] = 4

        self.act("legacy internal-name entry", _run)

    def _act_concurrency_soak(self) -> None:
        def _run() -> None:
            created = self.request(
                "POST",
                "/orders",
                body={
                    "order_id": "ORD-E",
                    "customer": "Soak",
                    "items": [{"sku": "SKU-E0", "qty": 1, "unit_price": "1.00"}],
                    "tags": [],
                    "gift_items": [],
                },
            )
            self.check(
                "soak order ORD-E created", created.status == 201, created.text[:200]
            )
            calls = [
                {
                    "method": "POST",
                    "path": "/internal/orders/ORD-E/patch",
                    "body": {"customer": f"Soak customer {index:02d}"},
                    "headers": {"Idempotency-Key": f"idem-soak-e-{index:03d}"},
                }
                for index in range(16)
            ]
            responses = self.parallel(calls)
            self.check(
                "16 concurrent internal patches all succeed",
                all(response.status == 200 for response in responses),
                str([response.status for response in responses]),
            )
            fetched = self.request("GET", "/orders/ORD-E")
            self.check(
                "soak order revision exactly 17 (create + 16 commits)",
                fetched.data["revision"] == 17,
                str(fetched.data.get("revision")),
            )
            self.check(
                "soak writes stayed inside ORD-E",
                fetched.data["order"]["customer"].startswith("Soak customer"),
            )
            for order_key in ("ORD-A", "ORD-B", "ORD-C", "ORD-D"):
                other = self.request("GET", f"/orders/{order_key}")
                self.check(
                    f"soak did not touch {order_key}",
                    other.data["revision"] == self.expected_revision[order_key],
                    f"{order_key} revision={other.data.get('revision')}",
                )

        self.act("concurrent soak on dedicated order", _run)

    def _compare_persisted(self) -> None:
        def _run() -> None:
            listing = self.request("GET", "/orders")
            actual_records = listing.data.get("orders", {}) if listing.data else {}
            for order_key, expected_order in self.expected_orders.items():
                record = actual_records.get(order_key)
                self.check(
                    f"persisted order {order_key} document equals expected",
                    record is not None and record.get("order") == expected_order,
                    json.dumps(
                        record.get("order") if record else None, ensure_ascii=False
                    )[:600],
                )
                self.check(
                    f"persisted order {order_key} revision equals {self.expected_revision[order_key]}",
                    record is not None
                    and record.get("revision") == self.expected_revision[order_key],
                    str(record.get("revision") if record else None),
                )
                self.check(
                    f"persisted order {order_key} remains open",
                    record is not None and record.get("status") == "open",
                    str(record.get("status") if record else None),
                )

            if self.persist_path is not None and self.persist_path.exists():
                on_disk = json.loads(self.persist_path.read_text(encoding="utf-8"))
                disk_orders = on_disk.get("orders", {})
                mismatches = []
                for order_key, expected_order in self.expected_orders.items():
                    if disk_orders.get(order_key, {}).get("order") != expected_order:
                        mismatches.append(order_key)
                self.check(
                    "orders.json on disk contains every expected final order",
                    not mismatches,
                    f"mismatched={mismatches} path={self.persist_path}",
                )

        self.act("compare actual persisted orders", _run)
