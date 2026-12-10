"""Tests for the catalog dispatch scenario.

Runs under both ``python -m unittest`` and ``pytest`` (no third-party
dependency). Every story beat is encoded as a deterministic test using
threading gates, so cancellation always happens while the shared request is
still in flight.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from catalog_dispatch import (  # noqa: E402
    AsyncCatalogCoordinator,
    CatalogCoordinator,
    Category,
    ScriptedTransport,
    resolve_link,
)

BASE_A = "https://catalog-a.example/inventory/"
BASE_B = "https://receiving-b.example/goods/"
REF = "details/63040"
URL_SHARED = resolve_link(BASE_A, REF)
URL_OTHER = resolve_link(BASE_B, REF)


def wait_until(predicate, timeout=5.0, interval=0.005):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class LinkResolutionTests(unittest.TestCase):
    def test_same_relative_link_different_bases_resolve_to_different_addresses(self):
        self.assertEqual(
            URL_SHARED, "https://catalog-a.example/inventory/details/63040")
        self.assertEqual(
            URL_OTHER, "https://receiving-b.example/goods/details/63040")
        self.assertNotEqual(URL_SHARED, URL_OTHER)

    def test_absolute_link_passes_through(self):
        absolute = "https://other.example/absolute/detail"
        self.assertEqual(resolve_link(BASE_A, absolute), absolute)

    def test_category_uses_its_own_base(self):
        category = Category("c1", base_url=BASE_A)
        self.assertEqual(category.key_for(link=REF), URL_SHARED)


class SharedCoalescingAndCancellationTests(unittest.TestCase):
    def setUp(self):
        self.gate = threading.Event()
        self.transport = ScriptedTransport()
        self.transport.script(
            URL_SHARED, body=b"ORIGINAL-MATERIAL", source=URL_SHARED,
            material="material-shared", gate=self.gate)
        self.coordinator = CatalogCoordinator(transport=self.transport)

    def test_two_categories_share_one_original_request_and_one_cancel_survives(self):
        duty = Category("duty", "值班分类", base_url=BASE_A)
        keeper = Category("keeper", "留守分类", base_url=BASE_A)

        sub_duty = self.coordinator.request(duty, link=REF)
        sub_keeper = self.coordinator.request(keeper, link=REF)

        call = self.transport.wait_for_call(URL_SHARED, timeout=5)
        self.assertIsNotNone(call)
        job = self.coordinator.wait_for_started(URL_SHARED, timeout=5)
        self.assertIsNotNone(job)
        self.assertIs(sub_duty.job, sub_keeper.job)
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(self.transport.call_urls(), [URL_SHARED])

        self.assertTrue(sub_duty.cancel("响应到达前值班侧取消"))
        cancel_record = self.coordinator.cancellations[0]
        self.assertEqual(cancel_record.category, "duty")
        self.assertEqual(cancel_record.remaining_waiters, 1)
        self.assertTrue(cancel_record.shared_request_continued)
        self.assertIsNotNone(cancel_record.cancelled_at)
        self.assertEqual(cancel_record.order, 1)

        self.gate.set()
        response = sub_keeper.wait_result(timeout=5)
        self.assertEqual(response.body, b"ORIGINAL-MATERIAL")
        self.assertIs(response, job.response)

        self.assertFalse(sub_duty.succeeded)
        self.assertIsNone(self.coordinator.confirmed_source("duty"))
        confirmation = self.coordinator.confirmed_source("keeper")
        self.assertIsNotNone(confirmation)
        self.assertEqual(confirmation.url, URL_SHARED)
        self.assertEqual(confirmation.material, "material-shared")

        fetch_record = self.coordinator.actual_fetches[0]
        self.assertEqual(fetch_record.status, "delivered")
        self.assertEqual(fetch_record.waiters_at_start, ["duty", "keeper"])
        self.assertEqual(fetch_record.waiters_at_completion, ["keeper"])
        self.assertTrue(fetch_record.shared)

    def test_cancel_after_delivery_is_noop(self):
        sub = self.coordinator.request("late-cancel", url=URL_SHARED)
        self.gate.set()
        sub.wait_result(timeout=5)
        self.assertTrue(sub.succeeded)
        self.assertFalse(sub.cancel("too late"))
        self.assertEqual(len(self.coordinator.cancellations), 0)


class DifferentSiteBaseTests(unittest.TestCase):
    def test_identical_relative_link_other_site_delivers_other_material(self):
        transport = ScriptedTransport()
        transport.script(URL_SHARED, body=b"MATERIAL-A", material="A")
        transport.script(URL_OTHER, body=b"MATERIAL-B", material="B")
        coordinator = CatalogCoordinator(transport=transport)

        shared = coordinator.request("cat-a", link=REF, base_url=BASE_A)
        receiving = coordinator.request("cat-r", link=REF, base_url=BASE_B)

        self.assertEqual(shared.wait_result(timeout=5).body, b"MATERIAL-A")
        self.assertEqual(receiving.wait_result(timeout=5).body, b"MATERIAL-B")

        self.assertEqual(transport.call_urls(), [URL_SHARED, URL_OTHER])
        sources = coordinator.audit().category_sources()
        self.assertEqual(sources["cat-a"]["url"], URL_SHARED)
        self.assertEqual(sources["cat-r"]["url"], URL_OTHER)
        self.assertNotEqual(sources["cat-a"]["material"], sources["cat-r"]["material"])


class BothCancelledLateBodyShiftIsolationTests(unittest.TestCase):
    def test_late_body_after_both_cancel_isolated_from_new_shift(self):
        late_url = resolve_link(BASE_A, "details/7777")
        gate = threading.Event()
        transport = ScriptedTransport()
        transport.script(late_url, body=b"LATE-BODY", material="late", gate=gate)
        coordinator = CatalogCoordinator(transport=transport)
        shift_one = coordinator.current_shift

        first = coordinator.request("c1", url=late_url)
        second = coordinator.request("c2", url=late_url)
        self.assertIsNotNone(transport.wait_for_call(late_url, timeout=5))
        job = coordinator.wait_for_started(late_url, timeout=5)
        self.assertIsNotNone(job)
        self.assertIs(first.job, second.job)

        self.assertTrue(first.cancel("取消一"))
        self.assertTrue(second.cancel("取消二"))
        records = [r for r in coordinator.cancellations if r.key == late_url]
        self.assertEqual([r.remaining_waiters for r in records], [1, 0])

        shift_two = coordinator.begin_shift(label="第二班次")
        self.assertEqual(shift_two.request_count, 0)

        gate.set()
        self.assertTrue(coordinator.wait_all_jobs(timeout=5))

        self.assertEqual(shift_two.fetch_records, [])
        self.assertEqual(shift_two.confirmations, [])
        self.assertEqual(shift_two.late_bodies, [])
        self.assertEqual(shift_two.cancellations, [])

        self.assertEqual(len(coordinator.orphaned_late_bodies), 1)
        orphan = coordinator.orphaned_late_bodies[0]
        self.assertEqual(orphan.url, late_url)
        self.assertEqual(orphan.originating_shift, shift_one.id)
        self.assertEqual(shift_one.late_bodies[0].url, late_url)
        self.assertIsNone(coordinator.confirmed_source("c1"))
        self.assertIsNone(coordinator.confirmed_source("c2"))

        fetch_record = coordinator.actual_fetches[0]
        self.assertEqual(fetch_record.status, "orphaned_late")
        self.assertEqual(fetch_record.waiters_at_completion, [])


class NextShiftPersistenceAndCountTests(unittest.TestCase):
    def test_reissue_and_persisted_relationship_accounting(self):
        gate_shared = threading.Event()
        transport = ScriptedTransport()
        transport.script(URL_SHARED, body=b"FIRST-SHARED", material="shared-1",
                          gate=gate_shared)
        transport.script(URL_OTHER, body=b"OTHER-SITE", material="other")
        transport.script(URL_SHARED, body=b"REISSUED", material="shared-reissue")

        coordinator = CatalogCoordinator(transport=transport)

        duty = Category("duty", base_url=BASE_A)
        keeper = Category("keeper", base_url=BASE_A)
        receiver = Category("receiver", base_url=BASE_B)

        sub_duty = coordinator.request(duty, link=REF)
        sub_keeper = coordinator.request(keeper, link=REF)
        sub_receiver = coordinator.request(receiver, link=REF)
        self.assertIsNotNone(transport.wait_for_call(URL_SHARED, timeout=5))
        self.assertIsNotNone(transport.wait_for_call(URL_OTHER, timeout=5))

        self.assertTrue(sub_duty.cancel("值班取消"))
        gate_shared.set()
        self.assertEqual(sub_keeper.wait_result(timeout=5).body, b"FIRST-SHARED")
        self.assertEqual(sub_receiver.wait_result(timeout=5).body, b"OTHER-SITE")

        shift_two = coordinator.begin_shift(label="第二班次")

        kept_keeper = coordinator.confirmed_result("keeper")
        kept_receiver = coordinator.confirmed_result("receiver")
        self.assertEqual(kept_keeper.body, b"FIRST-SHARED")
        self.assertEqual(kept_receiver.body, b"OTHER-SITE")

        reissue = coordinator.request(duty, link=REF, shift=shift_two)
        self.assertEqual(reissue.wait_result(timeout=5).body, b"REISSUED")

        audit = coordinator.audit()
        self.assertEqual(audit.requests_per_shift(), {"shift-1": 2, "shift-2": 1})
        self.assertEqual(
            [record.url for record in audit.actual_fetches],
            [URL_SHARED, URL_OTHER, URL_SHARED])
        self.assertEqual(transport.call_urls(),
                         [URL_SHARED, URL_OTHER, URL_SHARED])

        duty_confirmation = coordinator.confirmed_source("duty")
        self.assertEqual(duty_confirmation.shift_id, "shift-2")
        self.assertTrue(duty_confirmation.reissued)
        self.assertEqual(coordinator.confirmed_source("keeper").shift_id, "shift-1")
        self.assertEqual(coordinator.confirmed_source("receiver").shift_id, "shift-1")

        self.assertEqual(len(shift_two.fetch_records), 1)
        self.assertEqual(shift_two.fetch_records[0].waiters_at_start, ["duty"])
        self.assertEqual(len(audit.cancellations), 1)


class ConcurrentWaitersTests(unittest.TestCase):
    def test_many_threads_same_address_single_fetch(self):
        gate = threading.Event()
        transport = ScriptedTransport()
        transport.script(URL_SHARED, body=b"CONCURRENT", gate=gate)
        coordinator = CatalogCoordinator(transport=transport)

        outcomes = {}
        errors = []

        def worker(index):
            try:
                subscription = coordinator.request("c%d" % index, url=URL_SHARED)
                outcomes[index] = subscription.wait_result(timeout=5)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(index,)) for index in range(6)]
        for thread in threads:
            thread.start()

        call = transport.wait_for_call(URL_SHARED, timeout=5)
        self.assertIsNotNone(call)
        job = coordinator.wait_for_started(URL_SHARED, timeout=5)
        self.assertTrue(wait_until(lambda: len(job.subscriptions) == 6))

        gate.set()
        for thread in threads:
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())

        self.assertFalse(errors)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(len(outcomes), 6)
        self.assertTrue(all(response.body == b"CONCURRENT" for response in outcomes.values()))
        self.assertEqual(len(coordinator.relationships), 6)


class TransportFailureTests(unittest.TestCase):
    def test_failed_fetch_reports_error_to_waiters_and_no_confirmation(self):
        gate = threading.Event()
        transport = ScriptedTransport()
        transport.script(URL_SHARED, error=RuntimeError("server down"), gate=gate)
        coordinator = CatalogCoordinator(transport=transport)

        first = coordinator.request("c1", url=URL_SHARED)
        self.assertIsNotNone(transport.wait_for_call(URL_SHARED, timeout=5))
        job = coordinator.wait_for_started(URL_SHARED, timeout=5)
        self.assertIsNotNone(job)
        second = coordinator.request("c2", url=URL_SHARED)
        self.assertTrue(wait_until(lambda: len(job.subscriptions) == 2))

        gate.set()
        with self.assertRaises(RuntimeError):
            first.wait_result(timeout=5)
        with self.assertRaises(RuntimeError):
            second.wait_result(timeout=5)

        self.assertEqual(coordinator.actual_fetches[0].status, "failed")
        self.assertIsNone(coordinator.confirmed_source("c1"))
        self.assertIsNone(coordinator.confirmed_source("c2"))
        self.assertEqual(len(transport.calls), 1)


class CallableTransportAndBlockingFetchTests(unittest.TestCase):
    def test_plain_callable_fetcher_and_blocking_fetch(self):
        seen = []

        def fetcher(url):
            seen.append(url)
            return b"CALLABLE-MATERIAL:" + url.encode("utf-8")

        coordinator = CatalogCoordinator(transport=fetcher)
        response = coordinator.fetch("c1", link=REF, base_url=BASE_A, timeout=5)
        self.assertEqual(response.url, URL_SHARED)
        self.assertTrue(response.body.startswith(b"CALLABLE-MATERIAL:"))
        self.assertEqual(seen, [URL_SHARED])
        self.assertEqual(coordinator.confirmed_source("c1").url, URL_SHARED)

    def test_callable_returning_response_object(self):
        from catalog_dispatch import FetchResponse

        def fetcher(url):
            return FetchResponse(url=url, body=b"RESP-OBJ", material="obj-material")

        coordinator = CatalogCoordinator(transport=fetcher)
        response = coordinator.fetch("c2", url=URL_OTHER, timeout=5)
        self.assertEqual(response.material_id, "obj-material")


class AuditReportTests(unittest.TestCase):
    def test_report_is_json_serializable_and_contains_required_sections(self):
        transport = ScriptedTransport()
        transport.script(URL_SHARED, body=b"X", material="M")
        coordinator = CatalogCoordinator(transport=transport)
        sub = coordinator.request("c1", link=REF, base_url=BASE_A)
        sub.wait_result(timeout=5)
        report = coordinator.audit()
        payload = json.loads(report.to_json())
        for key in ("actual_fetches", "cancellations", "category_sources",
                    "orphaned_late_bodies", "shifts", "requests_per_shift"):
            self.assertIn(key, payload)
        self.assertIn("实际取数", report.render_text())
        self.assertIn("取消时点", report.render_text())
        self.assertIn("确认的来源", report.render_text())


class AsyncBridgeTests(unittest.TestCase):
    def test_async_cancel_one_keeps_other_delivered_on_shared_request(self):
        async def wait_async(predicate, timeout=5.0):
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout
            while loop.time() < deadline:
                if predicate():
                    return True
                await asyncio.sleep(0.005)
            return predicate()

        async def scenario():
            gate = threading.Event()
            transport = ScriptedTransport()
            transport.script(URL_SHARED, body=b"ASYNC-MATERIAL", gate=gate)
            coordinator = AsyncCatalogCoordinator(transport=transport)

            task_duty = asyncio.create_task(coordinator.request("async-duty", url=URL_SHARED))
            started = await coordinator.wait_started(URL_SHARED, timeout=5)
            self.assertIsNotNone(started)
            task_keeper = asyncio.create_task(coordinator.request("async-keeper", url=URL_SHARED))

            sync_coordinator = coordinator.coordinator
            job = sync_coordinator._active_by_key[URL_SHARED]
            self.assertTrue(await wait_async(lambda: len(job.subscriptions) == 2))

            task_duty.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task_duty

            cancel_records = sync_coordinator.cancellations
            self.assertEqual(len(cancel_records), 1)
            self.assertEqual(cancel_records[0].category, "async-duty")
            self.assertTrue(cancel_records[0].shared_request_continued)

            gate.set()
            response = await asyncio.wait_for(task_keeper, timeout=5)
            self.assertEqual(response.body, b"ASYNC-MATERIAL")
            self.assertEqual(transport.call_urls(), [URL_SHARED])
            self.assertEqual(sync_coordinator.confirmed_source("async-keeper").url, URL_SHARED)
            self.assertIsNone(sync_coordinator.confirmed_source("async-duty"))

        asyncio.run(scenario())


class RootFacadeTests(unittest.TestCase):
    def test_inventory_facade_reexports_canonical_api(self):
        import inventory

        from catalog_dispatch import CatalogCoordinator

        self.assertIs(inventory.InventoryCatalog, CatalogCoordinator)
        self.assertIs(inventory.CatalogService, CatalogCoordinator)
        self.assertTrue(hasattr(inventory, "InventoryCategory"))
        self.assertTrue(hasattr(inventory, "AsyncCatalogCoordinator"))


class ScenarioScriptTests(unittest.TestCase):
    def test_scenario_demo_passes_end_to_end(self):
        demo = os.path.join(ROOT, "scenario_demo.py")
        if not os.path.exists(demo):
            self.skipTest("scenario_demo.py absent")
        result = subprocess.run(
            [sys.executable, demo], cwd=ROOT,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
        )
        self.assertEqual(result.returncode, 0,
                         msg=(result.stdout.decode("utf-8", "replace")
                              + result.stderr.decode("utf-8", "replace")))
        self.assertIn(b"SCENARIO PASSED", result.stdout)
        report_path = os.path.join(ROOT, "audit_report.json")
        self.assertTrue(os.path.exists(report_path))
        with open(report_path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        self.assertEqual(payload["requests_per_shift"], {"shift-1": 3, "shift-2": 1})


if __name__ == "__main__":
    unittest.main(verbosity=2)
