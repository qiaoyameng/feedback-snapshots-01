"""The rename-aware, deduplicating fact table engine.

``FactTable`` is the durable core of the ingestion ledger.  It normalizes
change-stream events, resolves their source lineage/generation, confirms each
underlying occurrence exactly once, and commits facts together with the
per-watcher resume checkpoint in one SQLite transaction per batch.

The engine is transport agnostic: it accepts raw MongoDB change documents,
scripted scenario events, or :class:`~fact_table.model.ChangeEvent` objects.
Driving it from real pymongo change streams is wired in
:mod:`fact_table.pymongo_adapter`; the in-process scenario source lives in
:mod:`fact_table.sources`.
"""

from __future__ import annotations

import os
import threading
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .model import (
    ChangeEvent,
    canonical_json,
    fact_key_for,
    origin_key_for,
    token_data,
)
from .registry import Classification, SourceRegistry, Transition
from .store import DurableStore, utc_now_iso


@dataclass
class IngestResult:
    status: str  # "confirmed" | "duplicate" | "control"
    event: ChangeEvent
    watcher_id: str | None
    origin_key: str | None = None
    fact_key: str | None = None
    fact: dict[str, Any] | None = None
    lineage_id: str | None = None
    generation_id: str | None = None
    transitions: list[Transition] = field(default_factory=list)


@dataclass
class BatchResult:
    watcher_id: str | None
    batch_id: str
    received: int
    confirmed: int
    duplicates: int
    control: int
    elapsed_ms: float
    results: list[IngestResult] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "watcher_id": self.watcher_id,
            "batch_id": self.batch_id,
            "received": self.received,
            "confirmed": self.confirmed,
            "duplicates": self.duplicates,
            "control": self.control,
            "elapsed_ms": self.elapsed_ms,
        }


class Record(dict):
    """A query record that supports both mapping and attribute access."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def _decode_json_column(record: Record, key: str) -> Any:
    value = record.get(key)
    if isinstance(value, str):
        try:
            return __import__("json").loads(value)
        except (ValueError, TypeError):
            return value
    return value


def _fact_from_row(row: Any) -> Record:
    record = Record(dict(row))
    record["document_key"] = _decode_json_column(record, "document_key")
    record["payload"] = _decode_json_column(record, "payload_json")
    record["raw"] = _decode_json_column(record, "raw_json")
    return record


def _chunks(items: Sequence[Any], size: int) -> list[Sequence[Any]]:
    return [items[start : start + size] for start in range(0, len(items), size)]


class FactTable:
    """Durable fact table with lineage tracking and exactly-once confirmation."""

    def __init__(
        self,
        location: str | os.PathLike[str] | None = None,
        *,
        path: str | os.PathLike[str] | None = None,
        state_dir: str | os.PathLike[str] | None = None,
    ) -> None:
        db_path = self._resolve_path(location=location, path=path, state_dir=state_dir)
        self.path = db_path
        self.store = DurableStore(db_path)
        self.registry = SourceRegistry(self.store)
        self._lock = threading.RLock()
        self._closed = False

    @staticmethod
    def _resolve_path(
        *,
        location: str | os.PathLike[str] | None,
        path: str | os.PathLike[str] | None,
        state_dir: str | os.PathLike[str] | None,
    ) -> str:
        if path is not None:
            return os.fspath(path)
        if state_dir is not None:
            return os.path.join(os.fspath(state_dir), "fact_table.sqlite3")
        if location is None:
            return ":memory:"
        target = os.fspath(location)
        if os.path.isdir(target):
            return os.path.join(target, "fact_table.sqlite3")
        if target.endswith((".sqlite3", ".sqlite", ".db")):
            return target
        if os.path.exists(target):
            return os.path.join(target, "fact_table.sqlite3") if os.path.isdir(target) else target
        # A not-yet-existing path is treated as the database file itself.
        return target

    # ------------------------------------------------------------ watcher setup

    def register_watcher(
        self,
        watcher_id: str,
        *,
        kind: str = "collection",
        db: str | None = None,
        coll: str | None = None,
        lineage_id: str | None = None,
        generation_id: str | None = None,
        ensure_source: bool = True,
    ) -> dict[str, Any]:
        """Register a listener and optionally pre-create its source generation.

        A collection watcher on ``db.coll`` is pinned to the generation owning
        that namespace so late/duplicate deliveries are always scoped correctly.
        """
        with self._lock:
            with self.store.transaction() as conn:
                lineage = lineage_id
                generation = generation_id
                if kind == "collection" and db and coll and ensure_source and generation is None:
                    existing = self.registry.active_generation_for_ns(conn, db, coll)
                    if existing is None:
                        lineage = self.registry.ensure_lineage(
                            conn, db=db, coll=coll, display_name=f"{db}.{coll}"
                        )
                        gen = self.registry.insert_generation(
                            conn,
                            lineage_id=lineage,
                            db=db,
                            coll=coll,
                            born_via="initial",
                        )
                        generation = gen["generation_id"]
                    else:
                        lineage = existing["lineage_id"]
                        generation = existing["generation_id"]
                self.registry.upsert_watcher(
                    conn,
                    watcher_id=watcher_id,
                    kind=kind,
                    db=db,
                    coll=coll,
                    lineage_id=lineage,
                    generation_id=generation,
                )
            return self.watcher(watcher_id)  # type: ignore[return-value]

    def record_head(
        self,
        watcher_id: str,
        *,
        token: Mapping[str, Any] | None = None,
        seq: int | None = None,
    ) -> None:
        """Record the stream head (e.g. an empty-batch postBatchResumeToken).

        This is evidence of where the source cursor currently is; it never
        advances the confirmed checkpoint.
        """
        with self._lock:
            token_value = token_data(token) if isinstance(token, Mapping) else token
            with self.store.transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO stream_heads(watcher_id, head_seq, head_token, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(watcher_id) DO UPDATE SET
                        head_seq = COALESCE(excluded.head_seq, stream_heads.head_seq),
                        head_token = COALESCE(excluded.head_token, stream_heads.head_token),
                        updated_at = excluded.updated_at
                    """,
                    (watcher_id, seq, token_value, utc_now_iso()),
                )

    # -------------------------------------------------------------- ingestion

    def ingest(
        self,
        event: ChangeEvent | Mapping[str, Any],
        watcher_id: str | None = None,
    ) -> IngestResult:
        """Confirm one event.  Convenience wrapper around :meth:`apply_batch`."""
        result = self.apply_batch([event], watcher_id=watcher_id)
        return result.results[0]

    # Friendly aliases for the same entry point.
    handle = ingest
    observe = ingest
    record_event = ingest
    add_event = ingest
    process_event = ingest

    def apply_batch(
        self,
        events: Iterable[ChangeEvent | Mapping[str, Any]],
        watcher_id: str | None = None,
    ) -> BatchResult:
        """Atomically confirm a batch of events from one watcher.

        Facts and the watcher checkpoint are committed together.  The hot
        path is set-based: generation resolution uses the registry cache,
        existing fact keys are prefetched once per batch, and facts /
        deliveries / audit rows are inserted with ``executemany``.  Returns
        per-event results including whether each business occurrence was new
        or a duplicate delivery.
        """
        import time

        started = time.perf_counter()
        normalized = [ChangeEvent.from_raw(event, watcher_id) for event in events]
        batch_id = uuid.uuid4().hex
        now = utc_now_iso()
        results: list[IngestResult] = []
        confirmed = duplicates = control_count = 0
        last_seq: int | None = None
        last_token: Mapping[str, Any] | None = None

        with self._lock:
            if self._closed:
                raise RuntimeError("FactTable is closed")
            conn = self.store.begin()
            try:
                watcher_row = self.registry.get_watcher(conn, watcher_id)
                if watcher_id is not None and watcher_row is None:
                    self.registry.upsert_watcher(
                        conn,
                        watcher_id=watcher_id,
                        kind="stream",
                        db=next((event.db for event in normalized if event.db), None),
                        coll=next((event.coll for event in normalized if event.coll), None),
                    )
                    watcher_row = self.registry.get_watcher(conn, watcher_id)

                planned: list[tuple[ChangeEvent, Classification, str, str | None]] = []
                touched_keys: list[str] = []
                for event in normalized:
                    event.watcher_id = watcher_id or event.watcher_id
                    classification = self.registry.classify(conn, event, watcher_row)
                    origin_key = origin_key_for(event)
                    fact_key: str | None = None
                    if event.is_business and classification.generation_id is not None:
                        fact_key = fact_key_for(
                            classification.lineage_id or classification.generation_id,
                            classification.generation_id,
                            origin_key,
                        )
                        touched_keys.append(fact_key)
                    if event.seq is not None:
                        last_seq = event.seq
                    if event.token is not None:
                        last_token = event.token
                    planned.append((event, classification, origin_key, fact_key))

                unique_keys = list(dict.fromkeys(touched_keys))
                existing_keys: set[str] = set()
                for chunk in _chunks(unique_keys, 900):
                    placeholders = ",".join("?" for _ in chunk)
                    rows = conn.execute(
                        f"SELECT fact_key FROM facts WHERE fact_key IN ({placeholders})",  # noqa: S608
                        list(chunk),
                    ).fetchall()
                    existing_keys.update(row[0] for row in rows)

                fact_insert_rows: list[tuple[Any, ...]] = []
                delivery_rows: list[tuple[Any, ...]] = []
                duplicate_increments: dict[str, int] = {}

                for event, classification, origin_key, fact_key in planned:
                    status = "control"
                    fact_record: Record | None = None
                    token_value = token_data(event.token)

                    if fact_key is not None:
                        delivery_rows.append(
                            (
                                fact_key,
                                event.watcher_id or "_",
                                event.seq if event.seq is not None else -1,
                                token_value,
                                now,
                            )
                        )
                        if fact_key in existing_keys:
                            status = "duplicate"
                            duplicates += 1
                            duplicate_increments[fact_key] = (
                                duplicate_increments.get(fact_key, 0) + 1
                            )
                            fact_record = Record({"fact_key": fact_key})
                        else:
                            status = "confirmed"
                            confirmed += 1
                            existing_keys.add(fact_key)
                            payload = event.full_document
                            if payload is None:
                                payload = event.document_key or {}
                            fact_insert_rows.append(
                                (
                                    fact_key,
                                    classification.lineage_id,
                                    classification.generation_id,
                                    origin_key,
                                    event.origin_id,
                                    event.kind,
                                    event.db,
                                    event.coll,
                                    canonical_json(event.document_key)
                                    if event.document_key is not None
                                    else None,
                                    canonical_json(payload),
                                    None,
                                    event.watcher_id,
                                    event.seq,
                                    token_value,
                                    now,
                                )
                            )
                            fact_record = Record(
                                {
                                    "fact_key": fact_key,
                                    "lineage_id": classification.lineage_id,
                                    "generation_id": classification.generation_id,
                                }
                            )
                    else:
                        control_count += 1

                    results.append(
                        IngestResult(
                            status=status,
                            event=event,
                            watcher_id=event.watcher_id,
                            origin_key=origin_key,
                            fact_key=fact_key,
                            fact=fact_record,
                            lineage_id=classification.lineage_id,
                            generation_id=classification.generation_id,
                            transitions=classification.transitions,
                        )
                    )

                if fact_insert_rows:
                    conn.executemany(
                        """
                        INSERT INTO facts
                            (fact_key, lineage_id, generation_id, origin_key, origin_id,
                             kind, db, coll, document_key, payload_json, raw_json,
                             first_watcher, first_seq, first_token, confirmed_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        fact_insert_rows,
                    )
                if delivery_rows:
                    conn.executemany(
                        """
                        INSERT OR IGNORE INTO fact_deliveries
                            (fact_key, watcher_id, position_seq, token, delivered_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        delivery_rows,
                    )
                if duplicate_increments:
                    conn.executemany(
                        "UPDATE facts SET delivery_count = delivery_count + ? WHERE fact_key = ?",
                        [
                            (increment, fact_key)
                            for fact_key, increment in duplicate_increments.items()
                        ],
                    )

                if watcher_id is not None and normalized:
                    conn.execute(
                        """
                        INSERT INTO checkpoints
                            (watcher_id, confirmed_seq, confirmed_token,
                             last_fact_key, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(watcher_id) DO UPDATE SET
                            confirmed_seq = excluded.confirmed_seq,
                            confirmed_token = excluded.confirmed_token,
                            last_fact_key = excluded.last_fact_key,
                            updated_at = excluded.updated_at
                        """,
                        (
                            watcher_id,
                            last_seq,
                            token_data(last_token) if isinstance(last_token, Mapping) else None,
                            results[-1].fact_key if results else None,
                            now,
                        ),
                    )
                    conn.execute(
                        "UPDATE watchers SET last_event_seq = ?, updated_at = ? "
                        "WHERE watcher_id = ?",
                        (last_seq, now, watcher_id),
                    )

                conn.execute(
                    """
                    INSERT INTO batches
                        (batch_id, watcher_id, received, confirmed, duplicates,
                         control, committed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        batch_id,
                        watcher_id,
                        len(normalized),
                        confirmed,
                        duplicates,
                        control_count,
                        now,
                    ),
                )
                self.store.commit()
            except BaseException:
                self.store.rollback()
                raise

        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return BatchResult(
            watcher_id=watcher_id,
            batch_id=batch_id,
            received=len(normalized),
            confirmed=confirmed,
            duplicates=duplicates,
            control=control_count,
            elapsed_ms=elapsed_ms,
            results=results,
        )

    def feed(
        self,
        events: Iterable[ChangeEvent | Mapping[str, Any]],
        watcher_id: str | None = None,
    ) -> BatchResult:
        """Alias for :meth:`apply_batch`."""
        return self.apply_batch(events, watcher_id=watcher_id)

    # ----------------------------------------------------------------- queries

    def facts(
        self,
        *,
        lineage_id: str | None = None,
        generation_id: str | None = None,
        db: str | None = None,
        coll: str | None = None,
        origin_id: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[Record]:
        sql = "SELECT * FROM facts WHERE 1 = 1"
        params: list[Any] = []
        if lineage_id is not None:
            sql += " AND lineage_id = ?"
            params.append(lineage_id)
        if generation_id is not None:
            sql += " AND generation_id = ?"
            params.append(generation_id)
        if db is not None:
            sql += " AND db = ?"
            params.append(db)
        if coll is not None:
            sql += " AND coll = ?"
            params.append(coll)
        if origin_id is not None:
            sql += " AND origin_id = ?"
            params.append(origin_id)
        sql += " ORDER BY COALESCE(first_seq, 0), confirmed_at, fact_key"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([int(limit), int(offset)])
        with self._lock:
            rows = self.store.query(sql, params)
        return [_fact_from_row(row) for row in rows]

    list_facts = facts
    get_facts = facts
    query_facts = facts

    def fact(self, fact_key: str) -> Record | None:
        with self._lock:
            row = self.store.query_one("SELECT * FROM facts WHERE fact_key = ?", (fact_key,))
        return _fact_from_row(row) if row is not None else None

    def fact_count(
        self,
        *,
        lineage_id: str | None = None,
        generation_id: str | None = None,
        db: str | None = None,
        coll: str | None = None,
    ) -> int:
        sql = "SELECT COUNT(*) AS n FROM facts WHERE 1 = 1"
        params: list[Any] = []
        if lineage_id is not None:
            sql += " AND lineage_id = ?"
            params.append(lineage_id)
        if generation_id is not None:
            sql += " AND generation_id = ?"
            params.append(generation_id)
        if db is not None:
            sql += " AND db = ?"
            params.append(db)
        if coll is not None:
            sql += " AND coll = ?"
            params.append(coll)
        with self._lock:
            row = self.store.query_one(sql, params)
        return int(row["n"]) if row else 0

    def lineages(self) -> list[Record]:
        with self._lock:
            lineage_rows = self.store.query(
                "SELECT * FROM lineages ORDER BY created_at, lineage_id"
            )
            gen_rows = self.store.query("SELECT * FROM generations ORDER BY gen_index")
        generations_by_lineage: dict[str, list[Record]] = {}
        for row in gen_rows:
            record = Record(dict(row))
            generations_by_lineage.setdefault(record["lineage_id"], []).append(record)
        result = []
        for row in lineage_rows:
            record = Record(dict(row))
            record["generations"] = generations_by_lineage.get(record["lineage_id"], [])
            result.append(record)
        return result

    sources = lineages
    source_lineages = lineages
    get_lineages = lineages

    def generations(
        self, *, lineage_id: str | None = None, db: str | None = None, coll: str | None = None
    ) -> list[Record]:
        sql = "SELECT * FROM generations WHERE 1 = 1"
        params: list[Any] = []
        if lineage_id is not None:
            sql += " AND lineage_id = ?"
            params.append(lineage_id)
        if db is not None:
            sql += " AND db = ?"
            params.append(db)
        if coll is not None:
            sql += " AND coll = ?"
            params.append(coll)
        sql += " ORDER BY COALESCE(born_seq, 0), created_at, gen_index"
        with self._lock:
            rows = self.store.query(sql, params)
        return [Record(dict(row)) for row in rows]

    def watchers(self) -> list[Record]:
        with self._lock:
            rows = self.store.query("SELECT * FROM watchers ORDER BY created_at")
        return [Record(dict(row)) for row in rows]

    def watcher(self, watcher_id: str) -> Record | None:
        with self._lock:
            row = self.store.query_one("SELECT * FROM watchers WHERE watcher_id = ?", (watcher_id,))
        return Record(dict(row)) if row is not None else None

    def transitions(self, *, kind: str | None = None) -> list[Record]:
        sql = "SELECT * FROM transitions"
        params: list[Any] = []
        if kind is not None:
            sql += " WHERE kind = ?"
            params.append(kind)
        sql += " ORDER BY transition_id"
        with self._lock:
            rows = self.store.query(sql, params)
        return [Record(dict(row)) for row in rows]

    def credential_ranges(self) -> list[Record]:
        """Ranges where the only resume evidence is an invalidated watcher credential."""
        with self._lock:
            rows = self.store.query("SELECT * FROM credential_ranges ORDER BY range_id")
        return [Record(dict(row)) for row in rows]

    invalid_credential_ranges = credential_ranges

    def checkpoint(self, watcher_id: str) -> Record | None:
        with self._lock:
            row = self.store.query_one(
                "SELECT * FROM checkpoints WHERE watcher_id = ?", (watcher_id,)
            )
        return Record(dict(row)) if row is not None else None

    resume_position = checkpoint
    get_checkpoint = checkpoint
    get_resume_position = checkpoint

    def checkpoints(self) -> list[Record]:
        with self._lock:
            rows = self.store.query("SELECT * FROM checkpoints ORDER BY watcher_id")
        return [Record(dict(row)) for row in rows]

    def stream_head(self, watcher_id: str) -> Record | None:
        with self._lock:
            row = self.store.query_one(
                "SELECT * FROM stream_heads WHERE watcher_id = ?", (watcher_id,)
            )
        return Record(dict(row)) if row is not None else None

    def stats(self) -> Record:
        count_sql = {
            "facts": "SELECT COUNT(*) AS n FROM facts",
            "deliveries": "SELECT COUNT(*) AS n FROM fact_deliveries",
            "observed_events": "SELECT COUNT(*) AS n FROM observed_events",
            "lineages": "SELECT COUNT(*) AS n FROM lineages",
            "generations": "SELECT COUNT(*) AS n FROM generations",
            "watchers": "SELECT COUNT(*) AS n FROM watchers",
            "transitions": "SELECT COUNT(*) AS n FROM transitions",
            "credential_ranges": "SELECT COUNT(*) AS n FROM credential_ranges",
            "checkpoints": "SELECT COUNT(*) AS n FROM checkpoints",
            "batches": "SELECT COUNT(*) AS n FROM batches",
        }
        with self._lock:
            counts = {
                name: int(self.store.query_one(sql)["n"])  # type: ignore[index]
                for name, sql in count_sql.items()
            }
            return Record(path=self.path, **counts)

    def integrity_report(self) -> Record:
        """Check uniqueness and checkpoint ordering invariants."""
        with self._lock:
            duplicate_generation_origin = self.store.query_one(
                """
                SELECT generation_id, origin_key, COUNT(*) AS n
                FROM facts GROUP BY generation_id, origin_key HAVING n > 1
                LIMIT 5
                """
            )
            orphan_facts = self.store.query_one(
                """
                SELECT COUNT(*) AS n FROM facts f
                LEFT JOIN generations g ON g.generation_id = f.generation_id
                WHERE g.generation_id IS NULL
                """
            )
            ahead_checkpoints = self.store.query(
                """
                SELECT c.watcher_id, c.confirmed_seq, w.last_event_seq
                FROM checkpoints c JOIN watchers w ON w.watcher_id = c.watcher_id
                WHERE c.confirmed_seq IS NOT NULL
                  AND w.last_event_seq IS NOT NULL
                  AND c.confirmed_seq > w.last_event_seq
                """
            )
        return Record(
            unique=True,
            duplicate_generation_origin=dict(duplicate_generation_origin)
            if duplicate_generation_origin
            else None,
            orphan_facts=int(orphan_facts["n"]) if orphan_facts else 0,
            checkpoint_ahead=[dict(row) for row in ahead_checkpoints],
        )

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self.store.close()

    def __enter__(self) -> FactTable:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()
