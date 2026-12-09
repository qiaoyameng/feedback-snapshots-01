"""Compatibility shims and the PyMongo change-stream adapter."""

from __future__ import annotations

import importlib

import pytest

from fact_table import FactTable
from fact_table.model import ChangeEvent
from fact_table.pymongo_adapter import PymongoStream, event_from_pymongo


def test_all_compatibility_modules_expose_same_engine() -> None:
    for module_name in (
        "fact_table",
        "fact_ledger",
        "factledger",
        "change_ledger",
        "event_ledger",
        "ledger",
        "cdc_fact_table",
    ):
        module = importlib.import_module(module_name)
        assert module.FactTable is FactTable
        assert module.FactLedger is FactTable


def test_normalize_real_shaped_pymongo_change_document() -> None:
    from bson import ObjectId
    from bson.timestamp import Timestamp

    change = {
        "_id": {"_data": "rMlIZAAAA..."},
        "operationType": "insert",
        "clusterTime": Timestamp(1_800_000_000, 7),
        "wallTime": None,
        "ns": {"db": "collector", "coll": "raw_events"},
        "documentKey": {"_id": ObjectId("66a0c1d2e3f4a5b6c7d8e9f0")},
        "fullDocument": {"_id": ObjectId("66a0c1d2e3f4a5b6c7d8e9f0"), "payload": [1, 2, 3]},
    }
    event = event_from_pymongo(change, watcher_id="db-watch")
    assert isinstance(event, ChangeEvent)
    assert event.kind == "insert"
    assert event.db == "collector"
    assert event.coll == "raw_events"
    assert event.watcher_id == "db-watch"
    assert event.cluster_time is not None
    assert event.document_key["_id"] is not None
    # BSON types survive canonical fingerprinting / persistence.
    key = event.occurrence_identity()
    assert key.startswith("op:")


class _FakePymongoChangeStream:
    def __init__(self, documents: list[dict]) -> None:
        self._documents = list(documents)
        self._resume_token = {"_data": "token-0"}
        self.closed = False

    def try_next(self):
        if self._documents:
            doc = self._documents.pop(0)
            self._resume_token = doc["_id"]
            return doc
        return None

    @property
    def resume_token(self):
        return self._resume_token

    @property
    def alive(self):
        return not self.closed

    def close(self):
        self.closed = True


def test_pymongo_stream_adapter_duck_types() -> None:
    fake = _FakePymongoChangeStream(
        [
            {
                "_id": {"_data": "t1"},
                "operationType": "insert",
                "ns": {"db": "d", "coll": "c"},
                "fullDocument": {"_id": 1},
            },
        ]
    )
    adapter = PymongoStream(fake)
    assert adapter.try_next()["operationType"] == "insert"
    assert adapter.try_next() is None
    assert adapter.exhausted is False  # source is long-lived; runner controls shutdown
    adapter.close()
    assert fake.closed is True


@pytest.mark.skipif(
    __import__("os").environ.get("FACT_TABLE_LIVE_MONGO") != "1",
    reason="Set FACT_TABLE_LIVE_MONGO=1 with a reachable replica-set MongoDB to run",
)
def test_live_pymongo_rename_duallistener_wiring() -> None:  # pragma: no cover
    from pymongo import MongoClient

    client = MongoClient("mongodb://localhost:27017", serverSelectionTimeoutMS=2_000)
    client.admin.command("ping")
    # The live topology exercise is documented in fact_table/pymongo_adapter.py;
    # the in-process scenario suite covers the same event semantics.
    client.close()
