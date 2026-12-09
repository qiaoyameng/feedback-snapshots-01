"""Source lineage and generation tracking.

A physical ``(database, collection)`` namespace is not a stable source
identity in the rename scenario:

* Renaming ``old`` -> ``new`` is a *continuation* of the same ingestion line.
  The rename change event links the old generation to a new generation in
  the same lineage.  A collection watch on the old name is invalidated; the
  database watch keeps delivering the rename and the continued events.
* Reusing the old name for a brand-new ingestion line is a *new lineage*
  (a new source generation rooted at the recycled name).  Records from the
  two generations may be identical but must never be merged.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .model import ChangeEvent, token_data
from .store import DurableStore, utc_now_iso


@dataclass
class Transition:
    kind: str
    lineage_id: str | None = None
    generation_id: str | None = None
    watcher_id: str | None = None
    old_db: str | None = None
    old_coll: str | None = None
    new_db: str | None = None
    new_coll: str | None = None
    seq: int | None = None
    token: str | None = None
    detail: str | None = None


@dataclass
class Classification:
    lineage_id: str | None
    generation_id: str | None
    transitions: list[Transition] = field(default_factory=list)


def _new_id(prefix: str) -> str:
    import uuid

    return f"{prefix}_{uuid.uuid4().hex[:16]}"


class SourceRegistry:
    """Mutates lineage/generation/watcher state inside the caller's transaction."""

    def __init__(self, store: DurableStore) -> None:
        self.store = store
        self._ns_generation_cache: dict[tuple[str, str], list[dict[str, Any]]] = {}

    def _generations_for_ns(self, conn: Any, db: str, coll: str) -> list[dict[str, Any]]:
        """All generations for a namespace, cached for the process lifetime.

        Cache entries are kept current by :meth:`insert_generation` and
        :meth:`end_generation`; a reopened ledger builds a fresh cache.
        """
        key = (db, coll)
        cached = self._ns_generation_cache.get(key)
        if cached is None:
            rows = conn.execute(
                "SELECT * FROM generations WHERE db = ? AND coll = ? ORDER BY gen_index",
                (db, coll),
            ).fetchall()
            cached = [dict(row) for row in rows]
            self._ns_generation_cache[key] = cached
        return cached

    # ------------------------------------------------------------------ reads

    def get_lineage(self, conn: Any, lineage_id: str) -> dict[str, Any] | None:
        row = conn.execute("SELECT * FROM lineages WHERE lineage_id = ?", (lineage_id,)).fetchone()
        return dict(row) if row else None

    def get_generation(self, conn: Any, generation_id: str) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT * FROM generations WHERE generation_id = ?", (generation_id,)
        ).fetchone()
        return dict(row) if row else None

    def get_watcher(self, conn: Any, watcher_id: str | None) -> dict[str, Any] | None:
        if not watcher_id:
            return None
        row = conn.execute("SELECT * FROM watchers WHERE watcher_id = ?", (watcher_id,)).fetchone()
        return dict(row) if row else None

    def active_generation_for_ns(
        self, conn: Any, db: str | None, coll: str | None
    ) -> dict[str, Any] | None:
        if not db or not coll:
            return None
        for generation in reversed(self._generations_for_ns(conn, db, coll)):
            if generation.get("ended_reason") is None:
                return generation
        return None

    def generation_at_position(
        self,
        conn: Any,
        db: str | None,
        coll: str | None,
        seq: int | None,
    ) -> dict[str, Any] | None:
        """Return the generation owning ``(db, coll)`` at global position ``seq``.

        The lookup is strictly position-bounded: a generation ended by a
        rename at position ``R`` no longer owns positions after ``R``, so an
        event at a recycled name after the rename resolves to *no* generation
        and the caller performs name-reuse detection.
        """
        if not db or not coll:
            return None
        generations = self._generations_for_ns(conn, db, coll)
        if seq is None:
            for generation in reversed(generations):
                if generation.get("ended_reason") is None:
                    return generation
            return None
        for generation in reversed(generations):
            born_seq = generation.get("born_seq")
            ended_seq = generation.get("ended_seq")
            if (born_seq is None or born_seq <= seq) and (ended_seq is None or ended_seq >= seq):
                return generation
        return None

    def latest_generation_for_ns(
        self, conn: Any, db: str | None, coll: str | None
    ) -> dict[str, Any] | None:
        if not db or not coll:
            return None
        generations = self._generations_for_ns(conn, db, coll)
        return generations[-1] if generations else None

    def checkpoint_seq(self, conn: Any, watcher_id: str | None) -> int | None:
        if not watcher_id:
            return None
        row = conn.execute(
            "SELECT confirmed_seq FROM checkpoints WHERE watcher_id = ?", (watcher_id,)
        ).fetchone()
        return int(row["confirmed_seq"]) if row and row["confirmed_seq"] is not None else None

    # ----------------------------------------------------------------- writes

    def ensure_lineage(
        self,
        conn: Any,
        *,
        lineage_id: str | None = None,
        db: str | None,
        coll: str | None,
        display_name: str | None = None,
        status: str = "active",
        born_seq: int | None = None,
        token: str | None = None,
        note: str | None = None,
    ) -> str:
        lineage_id = lineage_id or _new_id("lin")
        existing = self.get_lineage(conn, lineage_id)
        if existing is None:
            conn.execute(
                """
                INSERT INTO lineages
                    (lineage_id, root_db, root_coll, display_name, status,
                     created_seq, created_token, created_at, note)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    lineage_id,
                    db,
                    coll,
                    display_name or f"{db or '?'}.{coll or '?'}",
                    status,
                    born_seq,
                    token_data(token) if isinstance(token, Mapping) else token,
                    utc_now_iso(),
                    note,
                ),
            )
        return lineage_id

    def insert_generation(
        self,
        conn: Any,
        *,
        lineage_id: str,
        db: str,
        coll: str,
        born_via: str,
        born_seq: int | None = None,
        token: Any = None,
    ) -> dict[str, Any]:
        row = conn.execute(
            "SELECT COALESCE(MAX(gen_index), 0) + 1 AS next_index "
            "FROM generations WHERE lineage_id = ?",
            (lineage_id,),
        ).fetchone()
        gen_index = int(row["next_index"])
        generation_id = _new_id("gen")
        conn.execute(
            """
            INSERT INTO generations
                (generation_id, lineage_id, gen_index, db, coll, born_via,
                 born_seq, born_token, ended_reason, ended_seq, ended_token, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?)
            """,
            (
                generation_id,
                lineage_id,
                gen_index,
                db,
                coll,
                born_via,
                born_seq,
                token_data(token) if isinstance(token, Mapping) else token,
                utc_now_iso(),
            ),
        )
        generation = self.get_generation(conn, generation_id)
        self._ns_generation_cache.setdefault((db, coll), []).append(generation)
        return generation

    def end_generation(
        self,
        conn: Any,
        generation_id: str,
        *,
        reason: str,
        seq: int | None = None,
        token: Any = None,
    ) -> None:
        token_value = token_data(token) if isinstance(token, Mapping) else token
        conn.execute(
            """
            UPDATE generations
               SET ended_reason = ?, ended_seq = COALESCE(?, ended_seq),
                   ended_token = COALESCE(?, ended_token)
             WHERE generation_id = ?
            """,
            (reason, seq, token_value, generation_id),
        )
        for cached_generations in self._ns_generation_cache.values():
            for cached in cached_generations:
                if cached.get("generation_id") == generation_id:
                    cached["ended_reason"] = reason
                    if seq is not None:
                        cached["ended_seq"] = seq
                    if token_value is not None:
                        cached["ended_token"] = token_value

    def upsert_watcher(
        self,
        conn: Any,
        *,
        watcher_id: str,
        kind: str = "stream",
        db: str | None = None,
        coll: str | None = None,
        lineage_id: str | None = None,
        generation_id: str | None = None,
        status: str | None = None,
        credential_state: str | None = None,
        last_event_seq: int | None = None,
    ) -> None:
        now = utc_now_iso()
        conn.execute(
            """
            INSERT INTO watchers
                (watcher_id, kind, db, coll, lineage_id, generation_id,
                 status, credential_state, last_event_seq, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 'active', 'valid', ?, ?, ?)
            ON CONFLICT(watcher_id) DO UPDATE SET
                kind = COALESCE(excluded.kind, watchers.kind),
                db = COALESCE(excluded.db, watchers.db),
                coll = COALESCE(excluded.coll, watchers.coll),
                lineage_id = COALESCE(excluded.lineage_id, watchers.lineage_id),
                generation_id = COALESCE(excluded.generation_id, watchers.generation_id),
                status = COALESCE(excluded.status, watchers.status),
                credential_state = COALESCE(excluded.credential_state, watchers.credential_state),
                last_event_seq = COALESCE(excluded.last_event_seq, watchers.last_event_seq),
                updated_at = excluded.updated_at
            """,
            (
                watcher_id,
                kind,
                db,
                coll,
                lineage_id,
                generation_id,
                last_event_seq,
                now,
                now,
            ),
        )

    def add_transition(self, conn: Any, transition: Transition, detail: str | None = None) -> None:
        conn.execute(
            """
            INSERT INTO transitions
                (kind, lineage_id, generation_id, watcher_id, old_db, old_coll,
                 new_db, new_coll, seq, token, detail, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                transition.kind,
                transition.lineage_id,
                transition.generation_id,
                transition.watcher_id,
                transition.old_db,
                transition.old_coll,
                transition.new_db,
                transition.new_coll,
                transition.seq,
                transition.token,
                detail or transition.detail,
                utc_now_iso(),
            ),
        )

    def add_credential_range(
        self,
        conn: Any,
        *,
        watcher_id: str | None,
        lineage_id: str | None,
        generation_id: str | None,
        db: str | None,
        coll: str | None,
        reason: str,
        from_seq: int | None,
        to_seq: int | None,
        token: Any = None,
    ) -> None:
        conn.execute(
            """
            INSERT INTO credential_ranges
                (watcher_id, lineage_id, generation_id, db, coll, reason,
                 from_seq, to_seq, token, resolved_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
            """,
            (
                watcher_id,
                lineage_id,
                generation_id,
                db,
                coll,
                reason,
                from_seq,
                to_seq,
                token_data(token) if isinstance(token, Mapping) else token,
                utc_now_iso(),
            ),
        )

    # ------------------------------------------------------------- classification

    def classify(
        self,
        conn: Any,
        event: ChangeEvent,
        watcher: dict[str, Any] | None,
    ) -> Classification:
        """Return the lineage/generation that owns ``event`` and record transitions."""
        if event.is_rename:
            return self._classify_rename(conn, event, watcher)
        if event.is_invalidate:
            return self._classify_invalidate(conn, event, watcher)
        if event.kind in ("drop", "dropdatabase"):
            return self._classify_drop(conn, event, watcher)
        return self._classify_data(conn, event, watcher)

    def _classify_rename(
        self, conn: Any, event: ChangeEvent, watcher: dict[str, Any] | None
    ) -> Classification:
        old_db = event.db or (watcher or {}).get("db")
        old_coll = event.coll or (watcher or {}).get("coll")
        new_db = event.to_db or old_db
        new_coll = event.to_coll

        old_gen = None
        if watcher and watcher.get("generation_id") and watcher.get("coll") == old_coll:
            old_gen = self.get_generation(conn, watcher["generation_id"])
        if old_gen is None and old_db and old_coll:
            old_gen = self.generation_at_position(conn, old_db, old_coll, event.seq)
        if old_gen is None and old_db and old_coll:
            lineage_id = self.ensure_lineage(
                conn, db=old_db, coll=old_coll, born_seq=event.seq, token=event.token
            )
            old_gen = self.insert_generation(
                conn,
                lineage_id=lineage_id,
                db=old_db,
                coll=old_coll,
                born_via="initial",
                born_seq=event.seq,
                token=event.token,
            )

        lineage_id = old_gen["lineage_id"] if old_gen else _new_id("lin")
        if old_gen is not None:
            self.end_generation(
                conn,
                old_gen["generation_id"],
                reason="renamed",
                seq=event.seq,
                token=event.token,
            )

        new_gen: dict[str, Any] | None = None
        if new_db and new_coll:
            existing = self.active_generation_for_ns(conn, new_db, new_coll)
            if existing is not None and existing["lineage_id"] == lineage_id:
                new_gen = existing
            else:
                new_gen = self.insert_generation(
                    conn,
                    lineage_id=lineage_id,
                    db=new_db,
                    coll=new_coll,
                    born_via="rename_continuation",
                    born_seq=event.seq,
                    token=event.token,
                )
            conn.execute(
                "UPDATE lineages SET status = 'continued' WHERE lineage_id = ?",
                (lineage_id,),
            )

        transition = Transition(
            kind="rename",
            lineage_id=lineage_id,
            generation_id=new_gen["generation_id"] if new_gen else None,
            watcher_id=event.watcher_id,
            old_db=old_db,
            old_coll=old_coll,
            new_db=new_db,
            new_coll=new_coll,
            seq=event.seq,
            token=token_data(event.token),
            detail="collection renamed; lineage continues at destination",
        )
        self.add_transition(conn, transition)
        return Classification(
            lineage_id=lineage_id,
            generation_id=new_gen["generation_id"]
            if new_gen
            else (old_gen["generation_id"] if old_gen else None),
            transitions=[transition],
        )

    def _classify_invalidate(
        self, conn: Any, event: ChangeEvent, watcher: dict[str, Any] | None
    ) -> Classification:
        transitions: list[Transition] = []
        lineage_id = watcher.get("lineage_id") if watcher else None
        generation_id = watcher.get("generation_id") if watcher else None
        db = watcher.get("db") if watcher else None
        coll = watcher.get("coll") if watcher else None

        if watcher is not None and event.watcher_id:
            conn.execute(
                """
                UPDATE watchers
                   SET status = 'invalidated', credential_state = 'invalidated',
                       updated_at = ?
                 WHERE watcher_id = ?
                """,
                (utc_now_iso(), event.watcher_id),
            )

        checkpoint_seq = self.checkpoint_seq(conn, event.watcher_id)
        self.add_credential_range(
            conn,
            watcher_id=event.watcher_id,
            lineage_id=lineage_id,
            generation_id=generation_id,
            db=db,
            coll=coll,
            reason="change_stream_invalidated",
            from_seq=checkpoint_seq,
            to_seq=event.seq,
            token=event.token,
        )

        transition = Transition(
            kind="invalidate",
            lineage_id=lineage_id,
            generation_id=generation_id,
            watcher_id=event.watcher_id,
            old_db=db,
            old_coll=coll,
            seq=event.seq,
            token=token_data(event.token),
            detail=(
                "collection watch returned invalidate; its resume credential "
                "can no longer continue this stream"
            ),
        )
        self.add_transition(conn, transition)
        transitions.append(transition)
        return Classification(
            lineage_id=lineage_id,
            generation_id=generation_id,
            transitions=transitions,
        )

    def _classify_drop(
        self, conn: Any, event: ChangeEvent, watcher: dict[str, Any] | None
    ) -> Classification:
        db = event.db or (watcher or {}).get("db")
        coll = event.coll or (watcher or {}).get("coll")
        generation = None
        if db and coll:
            generation = self.generation_at_position(conn, db, coll, event.seq)
            if generation is not None:
                self.end_generation(
                    conn,
                    generation["generation_id"],
                    reason=event.kind,
                    seq=event.seq,
                    token=event.token,
                )
        transition = Transition(
            kind=event.kind,
            lineage_id=generation["lineage_id"] if generation else None,
            generation_id=generation["generation_id"] if generation else None,
            watcher_id=event.watcher_id,
            old_db=db,
            old_coll=coll,
            seq=event.seq,
            token=token_data(event.token),
        )
        self.add_transition(conn, transition)
        return Classification(
            lineage_id=generation["lineage_id"] if generation else None,
            generation_id=generation["generation_id"] if generation else None,
            transitions=[transition],
        )

    def _classify_data(
        self, conn: Any, event: ChangeEvent, watcher: dict[str, Any] | None
    ) -> Classification:
        db = event.db
        coll = event.coll
        transition: Transition | None = None

        generation = None
        if watcher and watcher.get("generation_id") and watcher.get("kind") == "collection":
            if (not coll or watcher.get("coll") == coll) and (not db or watcher.get("db") == db):
                generation = self.get_generation(conn, watcher["generation_id"])

        if generation is None and db and coll:
            generation = self.generation_at_position(conn, db, coll, event.seq)

        if generation is None and db and coll:
            recycled = self.latest_generation_for_ns(conn, db, coll)
            if (
                recycled is not None
                and recycled["ended_reason"] == "renamed"
                and recycled["coll"] == coll
            ):
                lineage_id = self.ensure_lineage(
                    conn,
                    db=db,
                    coll=coll,
                    display_name=f"{db}.{coll} (reused name)",
                    born_seq=event.seq,
                    token=event.token,
                    note="old collection name reused by a new ingestion line",
                )
                generation = self.insert_generation(
                    conn,
                    lineage_id=lineage_id,
                    db=db,
                    coll=coll,
                    born_via="name_reuse",
                    born_seq=event.seq,
                    token=event.token,
                )
                transition = Transition(
                    kind="source_first_seen",
                    lineage_id=lineage_id,
                    generation_id=generation["generation_id"],
                    watcher_id=event.watcher_id,
                    old_db=db,
                    old_coll=coll,
                    seq=event.seq,
                    token=token_data(event.token),
                    detail="old name reused by a new source generation",
                )
                self.add_transition(conn, transition)
            else:
                lineage_id = self.ensure_lineage(
                    conn, db=db, coll=coll, born_seq=event.seq, token=event.token
                )
                generation = self.insert_generation(
                    conn,
                    lineage_id=lineage_id,
                    db=db,
                    coll=coll,
                    born_via="initial",
                    born_seq=event.seq,
                    token=event.token,
                )
                transition = Transition(
                    kind="source_first_seen",
                    lineage_id=lineage_id,
                    generation_id=generation["generation_id"],
                    watcher_id=event.watcher_id,
                    old_db=db,
                    old_coll=coll,
                    seq=event.seq,
                    token=token_data(event.token),
                    detail="first appearance of source namespace",
                )
                self.add_transition(conn, transition)

        if generation is None:
            return Classification(lineage_id=None, generation_id=None, transitions=[])

        if watcher is not None and event.watcher_id and not watcher.get("generation_id"):
            self.upsert_watcher(
                conn,
                watcher_id=event.watcher_id,
                kind=watcher.get("kind", "stream"),
                db=watcher.get("db") or db,
                coll=watcher.get("coll") or coll,
                lineage_id=generation["lineage_id"],
                generation_id=generation["generation_id"],
            )

        return Classification(
            lineage_id=generation["lineage_id"],
            generation_id=generation["generation_id"],
            transitions=[transition] if transition is not None else [],
        )
