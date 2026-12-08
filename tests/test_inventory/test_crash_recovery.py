#  Copyright 2018-Present The CloudEvents Authors
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""Hard-process-crash durability tests.

The worker runs in a real OS process and kills itself via ``os._exit`` either
inside the receipt transaction (before commit) or immediately after the
durable commit.  A second process reopens the same on-disk SQLite database,
proving receipt atomicity and exactly-once redelivery across process death.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from cloudevents.inventory import EventType, InventoryService, ScopeKey, Store
from cloudevents.inventory.worker import CRASH_EXIT_CODE

from .conftest import AUTHORIZED_SOURCE, WAREHOUSE, rows_by_sku


def _event(
    event_id: str, event_type: EventType, data: dict, mode: str = "structured"
) -> dict:
    return {
        "id": event_id,
        "source": AUTHORIZED_SOURCE,
        "type": event_type.value,
        "mode": mode,
        "data": data,
    }


def _full_scope_events() -> list[dict]:
    return [
        _event(
            "m-1",
            EventType.MANIFEST,
            {
                "warehouse": WAREHOUSE,
                "category": "CAT-A",
                "sequence": 1,
                "page_count": 2,
            },
            mode="binary",
        ),
        _event(
            "m-1-p1",
            EventType.PAGE,
            {
                "warehouse": WAREHOUSE,
                "category": "CAT-A",
                "sequence": 2,
                "manifest_id": "m-1",
                "page": 1,
                "page_count": 2,
                "items": [
                    {"sku": "a-1", "quantity": 10},
                    {"sku": "a-2", "quantity": 20},
                ],
            },
        ),
        _event(
            "m-1-p2",
            EventType.PAGE,
            {
                "warehouse": WAREHOUSE,
                "category": "CAT-A",
                "sequence": 3,
                "manifest_id": "m-1",
                "page": 2,
                "page_count": 2,
                "items": [{"sku": "a-3", "quantity": 30}],
            },
        ),
    ]


def _grants() -> list[dict]:
    return [{"source": AUTHORIZED_SOURCE, "warehouse": WAREHOUSE, "category": "CAT-A"}]


def _run_worker(
    db_path: Path, scenario_path: Path, crashes: list[str]
) -> subprocess.CompletedProcess:
    scenario = json.loads(scenario_path.read_text())
    scenario["crashes"] = crashes
    scenario_path.write_text(json.dumps(scenario))
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "cloudevents.inventory.worker",
            "--db",
            str(db_path),
            "--scenario",
            str(scenario_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def _write_scenario(path: Path, extra_events: list[dict] | None = None) -> Path:
    events = _full_scope_events() + (extra_events or [])
    scenario = {
        "grants": _grants(),
        "events": events,
        "crashes": [],
        "recover": False,
    }
    path.write_text(json.dumps(scenario))
    return path


def test_crash_before_manifest_receipt_rolls_back(tmp_path: Path) -> None:
    db_path = tmp_path / "inventory.db"
    scenario_path = _write_scenario(tmp_path / "scenario.json")

    crashed = _run_worker(
        db_path, scenario_path, ["before_receipt:m-1"]
    )
    assert crashed.returncode == CRASH_EXIT_CODE

    store = Store(str(db_path))
    try:
        assert store.get_receipt("m-1") is None
        assert store.has_event("m-1") is None
    finally:
        store.close()

    resumed = _run_worker(db_path, scenario_path, [])
    assert resumed.returncode == 0

    service = InventoryService(Store(str(db_path)))
    try:
        assert service.receipt("m-1") is not None
        report = service.recover()
        assert report.materialized_scopes == [ScopeKey(WAREHOUSE, "CAT-A")]
        assert rows_by_sku(service, ScopeKey(WAREHOUSE, "CAT-A")) == {
            "a-1": 10,
            "a-2": 20,
            "a-3": 30,
        }
    finally:
        service.store.close()


def test_crash_before_page_receipt_leaves_scope_incomplete(tmp_path: Path) -> None:
    db_path = tmp_path / "inventory.db"
    scenario_path = _write_scenario(tmp_path / "scenario.json")

    crashed = _run_worker(
        db_path, scenario_path, ["before_receipt:m-1-p2"]
    )
    assert crashed.returncode == CRASH_EXIT_CODE

    service = InventoryService(Store(str(db_path)))
    try:
        assert service.receipt("m-1-p1") is not None
        assert service.receipt("m-1-p2") is None
        report = service.recover()
        assert report.skipped_incomplete == [ScopeKey(WAREHOUSE, "CAT-A")]
        assert service.scope_rows(ScopeKey(WAREHOUSE, "CAT-A")) == []
    finally:
        service.store.close()

    resumed = _run_worker(db_path, scenario_path, [])
    assert resumed.returncode == 0

    service = InventoryService(Store(str(db_path)))
    try:
        receipt_ids = ("m-1", "m-1-p1", "m-1-p2")
        receipts = [service.receipt(event_id) for event_id in receipt_ids]
        assert all(receipt is not None for receipt in receipts)
        report = service.recover()
        assert report.materialized_scopes == [ScopeKey(WAREHOUSE, "CAT-A")]
        assert rows_by_sku(service, ScopeKey(WAREHOUSE, "CAT-A")) == {
            "a-1": 10,
            "a-2": 20,
            "a-3": 30,
        }
    finally:
        service.store.close()


def test_crash_after_delta_receipt_survives_and_dedupes(tmp_path: Path) -> None:
    delta = _event(
        "d-1",
        EventType.DELTA,
        {
            "warehouse": WAREHOUSE,
            "category": "CAT-A",
            "sequence": 9,
            "ops": [
                {"op": "upsert", "sku": "a-1", "quantity": 11},
                {"op": "delete", "sku": "a-2"},
            ],
        },
    )
    db_path = tmp_path / "inventory.db"
    scenario_path = _write_scenario(tmp_path / "scenario.json", [delta])

    crashed = _run_worker(db_path, scenario_path, ["after_receipt:d-1"])
    assert crashed.returncode == CRASH_EXIT_CODE

    service = InventoryService(Store(str(db_path)))
    try:
        receipt = service.receipt("d-1")
        assert receipt is not None
        assert receipt.durable is True
    finally:
        service.store.close()

    resumed = _run_worker(db_path, scenario_path, [])
    assert resumed.returncode == 0
    scenario_index = resumed.args.index("--scenario") + 1
    payload = json.loads(Path(resumed.args[scenario_index]).read_text())
    assert payload["crashes"] == []

    service = InventoryService(Store(str(db_path)))
    try:
        redelivered = service.receipt("d-1")
        assert redelivered is not None
        report = service.recover()
        assert report.deltas_applied == 1
        assert report.rows_deleted == 1
        assert rows_by_sku(service, ScopeKey(WAREHOUSE, "CAT-A")) == {
            "a-1": 11,
            "a-3": 30,
        }

        # A third delivery of the same event is a duplicate, never applied twice.
        again = _run_worker(db_path, scenario_path, [])
        assert again.returncode == 0
        second_report = service.recover()
        assert second_report.deltas_applied == 0
        assert rows_by_sku(service, ScopeKey(WAREHOUSE, "CAT-A")) == {
            "a-1": 11,
            "a-3": 30,
        }
    finally:
        service.store.close()


@pytest.mark.parametrize(
    "crash_event_id",
    ["m-1", "m-1-p1", "m-1-p2"],
)
@pytest.mark.parametrize("phase", ["before", "after"])
def test_receipt_boundary_for_every_event_kind(
    tmp_path: Path, phase: str, crash_event_id: str
) -> None:
    db_path = tmp_path / f"{phase}-{crash_event_id}.db"
    scenario_path = _write_scenario(tmp_path / f"{phase}-{crash_event_id}.json")

    crashed = _run_worker(
        db_path, scenario_path, [f"{phase}_receipt:{crash_event_id}"]
    )
    assert crashed.returncode == CRASH_EXIT_CODE

    after_crash = InventoryService(Store(str(db_path)))
    try:
        receipt = after_crash.receipt(crash_event_id)
        if phase == "before":
            assert receipt is None
        else:
            assert receipt is not None
    finally:
        after_crash.store.close()

    resumed = _run_worker(db_path, scenario_path, [])
    assert resumed.returncode == 0

    service = InventoryService(Store(str(db_path)))
    try:
        assert service.receipt(crash_event_id) is not None
        report = service.recover()
        assert report.materialized_scopes == [ScopeKey(WAREHOUSE, "CAT-A")]
        assert rows_by_sku(service, ScopeKey(WAREHOUSE, "CAT-A")) == {
            "a-1": 10,
            "a-2": 20,
            "a-3": 30,
        }
    finally:
        service.store.close()


def test_crash_before_delta_receipt_then_redelivery_applies_once(
    tmp_path: Path,
) -> None:
    delta = _event(
        "d-before",
        EventType.DELTA,
        {
            "warehouse": WAREHOUSE,
            "category": "CAT-A",
            "sequence": 9,
            "ops": [{"op": "delete", "sku": "a-2"}],
        },
    )
    db_path = tmp_path / "inventory-before-delta.db"
    scenario_path = _write_scenario(tmp_path / "before-delta.json", [delta])

    crashed = _run_worker(db_path, scenario_path, ["before_receipt:d-before"])
    assert crashed.returncode == CRASH_EXIT_CODE

    service = InventoryService(Store(str(db_path)))
    try:
        assert service.receipt("d-before") is None
    finally:
        service.store.close()

    resumed = _run_worker(db_path, scenario_path, [])
    assert resumed.returncode == 0

    service = InventoryService(Store(str(db_path)))
    try:
        assert service.receipt("d-before") is not None
        report = service.recover()
        assert report.deltas_applied == 1
        assert report.rows_deleted == 1
        assert rows_by_sku(service, ScopeKey(WAREHOUSE, "CAT-A")) == {
            "a-1": 10,
            "a-3": 30,
        }
    finally:
        service.store.close()


def test_recovery_can_run_in_a_fresh_process(tmp_path: Path) -> None:
    db_path = tmp_path / "inventory.db"
    scenario_path = _write_scenario(tmp_path / "fresh.json")
    completed = _run_worker(db_path, scenario_path, [])
    assert completed.returncode == 0

    recover_scenario = {
        "grants": _grants(),
        "events": [],
        "crashes": [],
        "recover": True,
    }
    recover_path = tmp_path / "recover.json"
    recover_path.write_text(json.dumps(recover_scenario))
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "cloudevents.inventory.worker",
            "--db",
            str(db_path),
            "--scenario",
            str(recover_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    output = json.loads(result.stdout)
    assert output["report"]["materialized_scopes"] == [[WAREHOUSE, "CAT-A"]]
    assert {row["sku"] for row in output["ledger"]} == {"a-1", "a-2", "a-3"}
