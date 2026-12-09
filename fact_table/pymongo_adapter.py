"""Adapter between real PyMongo change streams and the fact table engine.

The engine itself only depends on mapping-shaped change documents, so the
adapter is a thin duck-typed wrapper around
:class:`pymongo.synchronous.change_stream.ChangeStream` and
:class:`pymongo.asynchronous.change_stream.ChangeStream`.

Typical wiring (sync)::

    from pymongo import MongoClient
    from fact_table import FactTable
    from fact_table.pymongo_adapter import PymongoStream
    from fact_table.runner import WatchRunner, WatchSpec

    client = MongoClient("mongodb://localhost:27017")
    table = FactTable("./ledger-state")
    db_stream = PymongoStream(client["ingest"].watch(full_document="updateLookup"))
    runner = WatchRunner(table, [WatchSpec("db-watch", db_stream, kind="database", db="ingest")])
    runner.start()

On an ``invalidate`` event the collection stream is dead; the rename event
delivered by the database watch carries ``ns`` -> ``to`` and the lineage
registry records the continuation.  Open a new collection watch on ``to`` with
``start_after=<rename event _id>`` and add it as a new :class:`WatchSpec`.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .model import ChangeEvent


class PymongoStream:
    """Duck-typed sync change-stream wrapper consumed by :class:`WatchRunner`."""

    def __init__(self, change_stream: Any) -> None:
        self._cs = change_stream

    def try_next(self) -> Mapping[str, Any] | None:
        return self._cs.try_next()

    @property
    def resume_token(self) -> Mapping[str, Any] | None:
        return self._cs.resume_token

    @property
    def alive(self) -> bool:
        return bool(self._cs.alive)

    @property
    def exhausted(self) -> bool:
        return not self._cs.alive

    def close(self) -> None:
        self._cs.close()

    def __enter__(self) -> PymongoStream:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class AsyncPymongoStream:
    """Duck-typed async change-stream wrapper for :class:`AsyncWatchRunner`."""

    def __init__(self, change_stream: Any) -> None:
        self._cs = change_stream

    async def try_next(self) -> Mapping[str, Any] | None:
        return await self._cs.try_next()

    @property
    def resume_token(self) -> Mapping[str, Any] | None:
        return self._cs.resume_token

    @property
    def alive(self) -> bool:
        return bool(self._cs.alive)

    @property
    def exhausted(self) -> bool:
        return not self._cs.alive

    async def close(self) -> None:
        await self._cs.close()


def event_from_pymongo(change: Mapping[str, Any], watcher_id: str | None = None) -> ChangeEvent:
    """Normalize a raw PyMongo change document into a :class:`ChangeEvent`."""
    return ChangeEvent.from_raw(change, watcher_id=watcher_id)


def open_database_watch(
    client: Any,
    database: str,
    *,
    pipeline: list[dict[str, Any]] | None = None,
    full_document: str | None = "updateLookup",
    resume_after: Mapping[str, Any] | None = None,
    start_after: Mapping[str, Any] | None = None,
    max_await_time_ms: int | None = 1000,
    batch_size: int | None = None,
) -> PymongoStream:
    """Open a database-level change stream (receives rename events for all colls)."""
    watch = client[database].watch(
        pipeline=pipeline,
        full_document=full_document,
        resume_after=resume_after,
        start_after=start_after,
        max_await_time_ms=max_await_time_ms,
        batch_size=batch_size,
    )
    return PymongoStream(watch)


def open_collection_watch(
    client: Any,
    database: str,
    collection: str,
    *,
    pipeline: list[dict[str, Any]] | None = None,
    full_document: str | None = "updateLookup",
    resume_after: Mapping[str, Any] | None = None,
    start_after: Mapping[str, Any] | None = None,
    max_await_time_ms: int | None = 1000,
    batch_size: int | None = None,
) -> PymongoStream:
    """Open a collection-level change stream (invalidated by rename/drop)."""
    watch = client[database][collection].watch(
        pipeline=pipeline,
        full_document=full_document,
        resume_after=resume_after,
        start_after=start_after,
        max_await_time_ms=max_await_time_ms,
        batch_size=batch_size,
    )
    return PymongoStream(watch)


async def open_async_database_watch(
    client: Any,
    database: str,
    **kwargs: Any,
) -> AsyncPymongoStream:
    watch = await client[database].watch(**kwargs)
    return AsyncPymongoStream(watch)


async def open_async_collection_watch(
    client: Any,
    database: str,
    collection: str,
    **kwargs: Any,
) -> AsyncPymongoStream:
    watch = await client[database][collection].watch(**kwargs)
    return AsyncPymongoStream(watch)
