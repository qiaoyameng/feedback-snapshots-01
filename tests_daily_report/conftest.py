"""Shared pytest fixtures for the daily_report suite."""

from __future__ import annotations

import socket

import pytest

from daily_report.scenario import build_narrative_service
from daily_report.service import DailyReportService
from daily_report.store import MemoryStore


@pytest.fixture
def memory_store() -> MemoryStore:
    return MemoryStore()


@pytest.fixture
def service(memory_store: MemoryStore) -> DailyReportService:
    return DailyReportService(memory_store)


@pytest.fixture
def narrative():
    """The full Chinese-brief narrative scenario with signed v1/v2/v3."""
    return build_narrative_service()


def _mongodb_available(host: str = "localhost", port: int = 27017, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


@pytest.fixture
def mongomock_store():
    mongomock = pytest.importorskip("mongomock")
    from daily_report.mongo_store import MongoStore

    client = mongomock.MongoClient()
    store = MongoStore(client=client, db_name="daily_report_test", ensure_indexes=True)
    yield store
    store.close()


@pytest.fixture
def mongo_store():
    """Real MongoDB store; skipped when no server is reachable."""
    if not _mongodb_available():
        pytest.skip("no MongoDB server listening on localhost:27017")
    from daily_report.mongo_store import MongoStore

    try:
        store = MongoStore(
            uri="mongodb://localhost:27017",
            db_name="daily_report_pytest",
            ensure_indexes=False,
        )
        store.ping()
        store.create_indexes()
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"MongoDB not usable: {exc}")
    # Clean collections for an isolated run.
    for name in (
        "device_configs",
        "measurement_segments",
        "downtime_records",
        "corrections",
        "report_versions",
        "report_heads",
        "report_drafts",
    ):
        store.db[name].delete_many({})
    yield store
    for name in (
        "device_configs",
        "measurement_segments",
        "downtime_records",
        "corrections",
        "report_versions",
        "report_heads",
        "report_drafts",
    ):
        store.db[name].delete_many({})
    store.close()
