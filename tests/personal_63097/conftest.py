from __future__ import annotations

import os

import pytest_asyncio

from tortoise.context import tortoise_test_context

from .support import QueryCounter

MODEL_MODULE = "tests.personal_63097.scenario_models"
CONNECTION_LABEL = "quality"
APP_LABEL = "quality"


@pytest_asyncio.fixture
async def qdb():
    db_url = os.getenv("TORTOISE_TEST_DB", "sqlite://:memory:")
    async with tortoise_test_context(
        modules=[MODEL_MODULE],
        db_url=db_url,
        app_label=APP_LABEL,
        connection_label=CONNECTION_LABEL,
    ) as ctx:
        yield ctx


@pytest_asyncio.fixture
async def counter(qdb):
    connection = qdb.connections.get(CONNECTION_LABEL)
    query_counter = QueryCounter(connection)
    try:
        yield query_counter
    finally:
        query_counter.restore()
