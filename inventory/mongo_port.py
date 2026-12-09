"""Real PyMongo read-port adapter with provable snapshot versions.

Every together-read flow opens a **snapshot session**
(``client.start_session(snapshot=True)``).  The server chooses the snapshot
timestamp on the first read and returns it as ``atClusterTime``; the driver
then pins every later command in the session with
``readConcern.atClusterTime``.  This adapter records that timestamp as the
:class:`~inventory.contract.VersionToken` evidence and captures real
command/reply BSON sizes through a :class:`~pymongo.monitoring.CommandListener`.

Historical reopen seeds a fresh snapshot session with the issued token's
timestamp, which makes the driver send ``readConcern.atClusterTime`` for the
first command; an expired/unknown snapshot is translated into
:class:`~inventory.errors.SnapshotVersionUnavailable`.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any

import bson
from inventory.contract import ByteReport, OpBytes, VersionToken
from inventory.errors import (
    EvidenceReason,
    SnapshotVersionUnavailable,
    error_code,
    is_snapshot_history_error,
)
from inventory.ports import ReadPort, ReadResult, SnapshotHandle
from inventory.spec import QuerySpec
from pymongo.errors import ConfigurationError, OperationFailure, PyMongoError
from pymongo.mongo_client import MongoClient
from pymongo.monitoring import (
    CommandFailedEvent,
    CommandListener,
    CommandStartedEvent,
    CommandSucceededEvent,
)

_METERED_COMMANDS = {"count", "find", "getmore", "estimatedocumentcount"}
_BATCH_FIELDS = ("firstBatch", "nextBatch")


class CaptureListener(CommandListener):
    """Thread-safe recorder of command monitoring events for byte metering."""

    def __init__(self) -> None:
        self._events: list[tuple[str, Any]] = []
        self._lock = threading.Lock()

    def started(self, event: CommandStartedEvent) -> None:
        with self._lock:
            self._events.append(("started", event))

    def succeeded(self, event: CommandSucceededEvent) -> None:
        with self._lock:
            self._events.append(("succeeded", event))

    def failed(self, event: CommandFailedEvent) -> None:
        with self._lock:
            self._events.append(("failed", event))

    def mark(self) -> int:
        with self._lock:
            return len(self._events)

    def since(self, marker: int) -> list[tuple[str, Any]]:
        with self._lock:
            return list(self._events[marker:])


@dataclass
class _MongoSnapshot(SnapshotHandle):
    session: Any = None


class PyMongoReadPort(ReadPort):
    """Adapter over a synchronous :class:`~pymongo.MongoClient` collection.

    :param client: a connected (or lazily connecting) MongoClient.
    :param database: database name.
    :param collection: product collection name.
    :param meter: optional accumulator for per-operation byte records.
    :param listener: optional shared :class:`CaptureListener`; when the client
        was constructed with this listener the records carry real wire-level
        command/reply BSON sizes.
    :param owns_client: close the client when :meth:`close` is called.
    """

    def __init__(
        self,
        client: MongoClient,
        *,
        database: str,
        collection: str,
        meter: ByteReport | None = None,
        listener: CaptureListener | None = None,
        owns_client: bool = False,
    ) -> None:
        self._client = client
        self._database_name = database
        self._collection_name = collection
        self._collection = client[database][collection]
        self.meter = meter
        self.listener = listener or CaptureListener()
        self._owns_client = owns_client

    @classmethod
    def from_uri(
        cls,
        uri: str,
        *,
        database: str,
        collection: str,
        meter: ByteReport | None = None,
        **client_kwargs: Any,
    ) -> PyMongoReadPort:
        """Create a port with a instrumented :class:`MongoClient`."""
        listener = CaptureListener()
        client = MongoClient(uri, event_listeners=[listener], **client_kwargs)
        return cls(
            client,
            database=database,
            collection=collection,
            meter=meter,
            listener=listener,
            owns_client=True,
        )

    @property
    def collection(self) -> Any:
        return self._collection

    def insert_one(self, document: dict[str, Any]) -> Any:
        """Insert one document (used by benchmark seeding)."""
        return self._collection.insert_one(document).inserted_id

    def insert_many(self, documents: list[dict[str, Any]]) -> list[Any]:
        """Insert many documents (used by benchmark seeding)."""
        return list(self._collection.insert_many(documents).inserted_ids)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    # -- snapshot handles -------------------------------------------------

    def open_snapshot(self) -> SnapshotHandle:
        session = self._client.start_session(snapshot=True)
        return _MongoSnapshot(session=session)

    def open_version_snapshot(self, token: VersionToken) -> SnapshotHandle:
        session = self._client.start_session(snapshot=True)
        if token.timestamp is not None:
            # The driver pins snapshot sessions by resending the captured
            # atClusterTime in readConcern; seeding it reproduces the exact
            # issued version for historical reopen.
            session._snapshot_time = token.timestamp
        elif token.sequence is not None:
            session.end_session()
            raise SnapshotVersionUnavailable(
                EvidenceReason.UNKNOWN,
                "memory sequence tokens cannot be reopened against MongoDB",
                operation="open_version_snapshot",
            )
        else:
            session.end_session()
            raise SnapshotVersionUnavailable(
                EvidenceReason.UNKNOWN,
                "version token carries no cluster time",
                operation="open_version_snapshot",
            )
        return _MongoSnapshot(token=token, session=session)

    def close_snapshot(self, handle: SnapshotHandle) -> None:
        mongo_handle = handle if isinstance(handle, _MongoSnapshot) else None
        if mongo_handle is not None and mongo_handle.session is not None:
            try:
                mongo_handle.session.end_session()
            except PyMongoError:
                pass
            mongo_handle.session = None
        handle.closed = True

    # -- helpers ----------------------------------------------------------

    def _translate(self, exc: BaseException, operation: str) -> None:
        if isinstance(exc, OperationFailure) and is_snapshot_history_error(exc):
            raise SnapshotVersionUnavailable(
                EvidenceReason.SNAPSHOT_EXPIRED,
                str(exc),
                code=error_code(exc),
                operation=operation,
                cause=exc,
            ) from exc
        if (
            isinstance(exc, (OperationFailure, ConfigurationError))
            and "snapshot" in str(exc).lower()
        ):
            raise SnapshotVersionUnavailable(
                EvidenceReason.SNAPSHOT_UNSUPPORTED,
                f"{type(exc).__name__}: {exc}",
                code=error_code(exc),
                operation=operation,
                cause=exc,
            ) from exc

    def _token_for(self, handle: _MongoSnapshot, events: list[tuple[str, Any]]) -> VersionToken:
        session = handle.session
        timestamp = getattr(session, "_snapshot_time", None)
        if not isinstance(timestamp, bson.Timestamp):
            for kind, event in reversed(events):
                if kind != "succeeded":
                    continue
                reply = getattr(event, "reply", None)
                if not isinstance(reply, dict):
                    continue
                candidate = reply.get("atClusterTime")
                if candidate is None and isinstance(reply.get("cursor"), dict):
                    candidate = reply["cursor"].get("atClusterTime")
                if isinstance(candidate, bson.Timestamp):
                    timestamp = candidate
                    break
        session_id = None
        try:
            if session is not None and session._server_session is not None:
                session_id = dict(session.session_id)
        except Exception:  # pragma: no cover - defensive around session teardown
            session_id = None
        if isinstance(timestamp, bson.Timestamp):
            return VersionToken(
                timestamp=timestamp,
                session_id=session_id,
                origin="server-atClusterTime",
            )
        return VersionToken(session_id=session_id, origin="server-unresolved")

    def _bytes_from_events(
        self,
        label: str,
        events: list[tuple[str, Any]],
        *,
        fallback_request: int,
        fallback_decoded: int,
        fallback_documents: int,
    ) -> OpBytes:
        started_by_request: dict[int, CommandStartedEvent] = {}
        succeeded: list[CommandSucceededEvent] = []
        for kind, event in events:
            if kind == "started" and isinstance(event, CommandStartedEvent):
                started_by_request[event.request_id] = event
            elif kind == "succeeded" and isinstance(event, CommandSucceededEvent):
                succeeded.append(event)

        request_bytes = 0
        response_bytes = 0
        decoded_bytes = 0
        documents = 0
        matched = False
        for event in succeeded:
            if event.command_name.lower() not in _METERED_COMMANDS:
                continue
            started = started_by_request.get(event.request_id)
            command = started.command if started is not None else None
            if command is not None:
                request_bytes += len(bson.encode(command))
            reply = event.reply
            if isinstance(reply, dict):
                response_bytes += len(bson.encode(reply))
                batches: list[list[Any]] = []
                for field_name in _BATCH_FIELDS:
                    cursor = reply.get("cursor")
                    if isinstance(cursor, dict) and isinstance(cursor.get(field_name), list):
                        batches.append(cursor[field_name])
                if "n" in reply and event.command_name.lower() == "count":
                    pass
                for batch in batches:
                    documents += len(batch)
                    for document in batch:
                        if isinstance(document, dict):
                            decoded_bytes += len(bson.encode(document))
            matched = True

        if not matched:
            return OpBytes(
                label=label,
                request_bytes=fallback_request,
                response_bytes=0,
                decoded_bytes=fallback_decoded,
                documents=fallback_documents,
            )
        return OpBytes(
            label=label,
            request_bytes=request_bytes or fallback_request,
            response_bytes=response_bytes,
            decoded_bytes=decoded_bytes or fallback_decoded,
            documents=documents or fallback_documents,
        )

    def _record(self, record: OpBytes) -> OpBytes:
        if self.meter is not None:
            self.meter.add(record)
        return record

    # -- ReadPort implementation -----------------------------------------

    def exact_count(self, spec: QuerySpec, handle: SnapshotHandle) -> ReadResult[int]:
        mongo_handle = handle if isinstance(handle, _MongoSnapshot) else None
        session = mongo_handle.session if mongo_handle is not None else None
        marker = self.listener.mark()
        try:
            count = self._collection.count_documents(spec.filter, session=session)
        except Exception as exc:
            self._translate(exc, spec.label)
            raise
        events = self.listener.since(marker)
        token = (
            self._token_for(mongo_handle, events) if mongo_handle is not None else VersionToken()
        )
        record = self._bytes_from_events(
            spec.label,
            events,
            fallback_request=len(
                bson.encode({"count": self._collection_name, "query": spec.filter})
            ),
            fallback_decoded=0,
            fallback_documents=0,
        )
        self._record(record)
        if mongo_handle is not None:
            handle.token = token
        return ReadResult(value=count, version=token, bytes=record)

    def find_page(
        self, spec: QuerySpec, handle: SnapshotHandle
    ) -> ReadResult[list[dict[str, Any]]]:
        mongo_handle = handle if isinstance(handle, _MongoSnapshot) else None
        session = mongo_handle.session if mongo_handle is not None else None
        marker = self.listener.mark()
        try:
            cursor = self._collection.find(
                spec.filter,
                projection=spec.projection,
                sort=spec.sort,
                skip=spec.skip,
                limit=spec.limit,
                session=session,
            )
            items = list(cursor)
        except Exception as exc:
            self._translate(exc, spec.label)
            raise
        events = self.listener.since(marker)
        token = (
            self._token_for(mongo_handle, events) if mongo_handle is not None else VersionToken()
        )
        decoded_fallback = sum(len(bson.encode(item)) for item in items)
        record = self._bytes_from_events(
            spec.label,
            events,
            fallback_request=len(bson.encode(spec.command_document())),
            fallback_decoded=decoded_fallback,
            fallback_documents=len(items),
        )
        self._record(record)
        if mongo_handle is not None:
            handle.token = token
        return ReadResult(value=items, version=token, bytes=record)

    def estimated_count(self) -> ReadResult[int]:
        marker = self.listener.mark()
        try:
            count = self._collection.estimated_document_count()
        except Exception as exc:
            self._translate(exc, "estimated-document-count")
            raise
        events = self.listener.since(marker)
        record = self._bytes_from_events(
            "estimated-document-count",
            events,
            fallback_request=len(bson.encode({"estimatedDocumentCount": self._collection_name})),
            fallback_decoded=0,
            fallback_documents=0,
        )
        self._record(record)
        return ReadResult(value=count, version=VersionToken(origin="metadata"), bytes=record)

    def legacy_count(self, query: dict[str, Any]) -> int:
        try:
            return self._collection.count_documents(query)
        except Exception as exc:
            self._translate(exc, "legacy-count")
            raise

    def legacy_find_all(
        self, query: dict[str, Any], sort: list[tuple[str, int]]
    ) -> ReadResult[list[dict[str, Any]]]:
        marker = self.listener.mark()
        try:
            cursor = self._collection.find(query, sort=sort)
            items = list(cursor)
        except Exception as exc:
            self._translate(exc, "legacy-full-scan")
            raise
        events = self.listener.since(marker)
        spec = QuerySpec(label="legacy-full-scan", filter=query, sort=sort)
        decoded_fallback = sum(len(bson.encode(item)) for item in items)
        record = self._bytes_from_events(
            "legacy-full-scan",
            events,
            fallback_request=len(bson.encode(spec.command_document())),
            fallback_decoded=decoded_fallback,
            fallback_documents=len(items),
        )
        self._record(record)
        return ReadResult(value=items, version=VersionToken(origin="live-unpinned"), bytes=record)


__all__ = ["CaptureListener", "PyMongoReadPort"]
