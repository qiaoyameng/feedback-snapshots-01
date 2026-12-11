"""Durable reconciliation of GCS delivery directories.

The delivery side of an inventory can move from one prefix (``old/``) to
another (``current/``).  During the move the intake ledger has to keep a single
answer per item even though the source may replay notifications, serve a
partial listing, or restart in the middle of a batch.

The rules implemented here are deliberately strict:

* A directory listing only proves absence once **every** page has arrived and
  the completed inventory carries a coverage declaration for the prefix.
  A cached first page with a next-page token is therefore never enough to
  retire anything.
* An explicit withdrawal notification is authoritative and may retire an item
  while a listing is still incomplete.
* Migration aliases collapse two source references into one canonical item, so
  the item is counted once and its ownership follows the new directory.
* A completed full inventory is a watermark.  Notifications at or below the
  declared coverage are recorded as covered by that inventory and cannot
  change the ledger again, while later notifications still apply normally.
* The source cursor advances in the same transaction that persists a
  notification.  A process that dies after reading a notification but before
  committing it will see that notification again on reopen; applying it is
  idempotent and an already effective withdrawal is never counted twice.

The module is self contained and only uses the standard library so it can be
used by the filesystem, by operators, and by tests without credentials.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

__all__ = [
    "ACTIVE",
    "COMPLETE",
    "COVERED",
    "EFFECTIVE",
    "ALREADY_EFFECTIVE",
    "RETIRED",
    "DeliveryReconciler",
    "DeliveryLedger",
    "InventoryReconciler",
    "Reconciler",
    "InventoryPage",
    "ReconcileError",
    "IncompleteManifestError",
    "ManifestConflict",
    "SimulatedCrash",
    "main",
]

SCHEMA_VERSION = 1
ACTIVE = "active"
RETIRED = "retired"
COLLECTING = "collecting"
COMPLETE = "complete"

ADD = "add"
WITHDRAW = "withdraw"

EFFECTIVE = "effective"
COVERED = "covered"
ALREADY_EFFECTIVE = "already_effective"
DUPLICATE = "duplicate"

_SOURCE_ACTIONS = {ADD, "intake", "arrival", "upsert", WITHDRAW, "withdrawal", "remove"}


class ReconcileError(RuntimeError):
    """Base error for invalid reconciliation input."""


class IncompleteManifestError(ReconcileError):
    """Raised when a manifest is used as a full inventory before it is whole."""


class ManifestConflict(ReconcileError):
    """Raised when the same page or manifest is replayed with different data."""


class SimulatedCrash(RuntimeError):
    """Raised by :meth:`DeliveryReconciler.ingest` to model a process exit."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _under(prefix: str | None, path: str | None) -> bool:
    if prefix is None:
        return True
    if path is None:
        return False
    prefix = prefix.rstrip("/")
    if not prefix:
        return True
    return path == prefix or path.startswith(prefix + "/")


def _normalise_action(action: str) -> str:
    action = action.lower()
    if action in {"add", "intake", "arrival", "upsert"}:
        return ADD
    if action in {"withdraw", "withdrawal", "remove", "delete", "retire"}:
        return WITHDRAW
    raise ReconcileError(f"Unknown notification action: {action!r}")


@dataclass(frozen=True)
class InventoryPage:
    """One page of a delivery-directory listing.

    ``next_page_token`` is kept separate from ``is_last`` on purpose.  A
    collector that only has a cached first page still carries a token, and it
    must not be mistaken for a complete listing.
    """

    page_no: int
    items: Sequence[str]
    next_page_token: str | None = None
    is_last: bool | None = None

    def last(self) -> bool:
        if self.is_last is not None:
            return bool(self.is_last)
        return self.next_page_token is None

    @classmethod
    def from_mapping(cls, page: Mapping[str, Any]) -> "InventoryPage":
        page_no = page.get("page_no", page.get("page", page.get("index")))
        if page_no is None:
            raise ReconcileError("A page needs page_no/page/index.")
        items = page.get("items", page.get("names", page.get("objects", [])))
        normalised = []
        for item in items:
            if isinstance(item, Mapping):
                name = item.get("name", item.get("item_id", item.get("id")))
                if name is None:
                    raise ReconcileError(f"Page item has no name: {item!r}")
                normalised.append(str(name))
            else:
                normalised.append(str(item))
        return cls(
            page_no=int(page_no),
            items=normalised,
            next_page_token=page.get("next_page_token", page.get("nextPageToken")),
            is_last=page.get("is_last", page.get("last")),
        )


class DeliveryReconciler:
    """SQLite-backed ledger for delivery inventory reconciliation.

    Parameters
    ----------
    path:
        Database file.  ``":memory:"`` is accepted for tests.
    create:
        Create the schema when the database is new.
    """

    def __init__(self, path: str | Path = ":memory:", *, create: bool = True):
        self.path = str(path)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        if create:
            self._init_schema()

    # ------------------------------------------------------------------
    # lifecycle and schema
    # ------------------------------------------------------------------
    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "DeliveryReconciler":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS items (
                item_id TEXT PRIMARY KEY,
                canonical_id TEXT NOT NULL,
                location TEXT,
                status TEXT NOT NULL CHECK (status IN ('active', 'retired')),
                reason TEXT,
                manifest_id TEXT,
                generation INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS aliases (
                alias_id TEXT PRIMARY KEY,
                canonical_id TEXT NOT NULL,
                reason TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS manifests (
                manifest_id TEXT PRIMARY KEY,
                scope_prefix TEXT NOT NULL,
                state TEXT NOT NULL CHECK (state IN ('collecting', 'complete')),
                coverage_declared INTEGER NOT NULL DEFAULT 0,
                covers_through INTEGER,
                last_page INTEGER,
                created_at TEXT NOT NULL,
                completed_at TEXT
            );
            CREATE TABLE IF NOT EXISTS manifest_pages (
                manifest_id TEXT NOT NULL,
                page_no INTEGER NOT NULL,
                is_last INTEGER NOT NULL,
                next_page_token TEXT,
                items TEXT NOT NULL,
                PRIMARY KEY (manifest_id, page_no)
            );
            CREATE TABLE IF NOT EXISTS coverage (
                manifest_id TEXT NOT NULL,
                prefix TEXT NOT NULL,
                covers_through INTEGER,
                PRIMARY KEY (manifest_id, prefix)
            );
            CREATE TABLE IF NOT EXISTS notifications (
                notification_id TEXT PRIMARY KEY,
                sequence INTEGER NOT NULL,
                kind TEXT NOT NULL CHECK (kind IN ('add', 'withdraw')),
                item_id TEXT NOT NULL,
                source_dir TEXT,
                state TEXT NOT NULL,
                manifest_id TEXT,
                replays INTEGER NOT NULL DEFAULT 0,
                detail TEXT,
                applied_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS receipts (
                receipt_id TEXT PRIMARY KEY,
                notification_id TEXT NOT NULL,
                disposition TEXT NOT NULL,
                effective INTEGER NOT NULL,
                manifest_id TEXT,
                detail TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS intake_ledger (
                entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id TEXT NOT NULL,
                notification_id TEXT,
                event TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS source_cursor (
                source TEXT PRIMARY KEY,
                position INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS journal (
                entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
                event TEXT NOT NULL,
                subject TEXT,
                detail TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )
        self.conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        self.conn.commit()

    def _meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else row["value"]

    def _set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def _journal(self, event: str, subject: str | None, detail: Mapping[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO journal(event, subject, detail, created_at) VALUES (?, ?, ?, ?)",
            (event, subject, _json(detail), _now()),
        )

    # ------------------------------------------------------------------
    # item ownership
    # ------------------------------------------------------------------
    def register_item(self, item_id: str, *, location: str | None = None) -> dict[str, Any]:
        """Register an item as present in the intake ledger."""
        item_id = str(item_id)
        canonical = self._canonical_of(item_id)
        if canonical != item_id:
            # Registering the old reference again does not resurrect it or
            # change where the canonical reference lives.
            self.register_item(canonical)
            if location is not None:
                self.conn.execute(
                    "UPDATE items SET location = ?, updated_at = ? WHERE item_id = ?",
                    (location, _now(), item_id),
                )
                self.conn.commit()
            return self.resolve(item_id)
        row = self._item_row(item_id)
        if row is None:
            canonical = self._canonical_of(item_id)
            self.conn.execute(
                "INSERT INTO items(item_id, canonical_id, location, status, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (item_id, canonical, location, ACTIVE, _now()),
            )
        elif row["status"] == RETIRED:
            canonical = row["canonical_id"] or self._canonical_of(item_id)
            self.conn.execute(
                "UPDATE items SET status = ?, reason = NULL, manifest_id = NULL, "
                "generation = generation + 1, location = COALESCE(?, location), "
                "updated_at = ? WHERE item_id = ?",
                (ACTIVE, location, _now(), item_id),
            )
            canonical = canonical or item_id
        else:
            canonical = row["canonical_id"]
            if location is not None:
                self.conn.execute(
                    "UPDATE items SET location = ?, updated_at = ? WHERE item_id = ?",
                    (location, _now(), item_id),
                )
        self._journal("item_present", item_id, {"location": location})
        self.conn.commit()
        return self.resolve(item_id, _canonical=canonical)

    def declare_identity(
        self,
        alias_id: str,
        canonical_id: str,
        *,
        alias_location: str | None = None,
        canonical_location: str | None = None,
    ) -> dict[str, Any]:
        """Declare that two source references are the same item.

        Ownership follows ``canonical_id`` (normally the reference in the new
        directory).  The old reference is retired with reason ``migrated`` and
        is not counted on its own.
        """
        alias_id, canonical_id = str(alias_id), str(canonical_id)
        self.register_item(canonical_id, location=canonical_location)
        self.conn.execute(
            "INSERT INTO aliases(alias_id, canonical_id, reason, created_at) "
            "VALUES (?, ?, 'migration', ?) "
            "ON CONFLICT(alias_id) DO UPDATE SET canonical_id = excluded.canonical_id",
            (alias_id, canonical_id, _now()),
        )
        row = self._item_row(alias_id)
        if row is None:
            self.conn.execute(
                "INSERT INTO items(item_id, canonical_id, location, status, reason, updated_at) "
                "VALUES (?, ?, ?, ?, 'migrated', ?)",
                (alias_id, canonical_id, alias_location, RETIRED, _now()),
            )
        else:
            self.conn.execute(
                "UPDATE items SET canonical_id = ?, location = COALESCE(?, location), "
                "status = ?, reason = 'migrated', manifest_id = NULL, "
                "generation = generation + 1, updated_at = ? WHERE item_id = ?",
                (canonical_id, alias_location, RETIRED, _now(), alias_id),
            )
        self._journal(
            "identity_declared",
            alias_id,
            {"canonical_id": canonical_id, "alias_location": alias_location},
        )
        self.conn.commit()
        return self.resolve(alias_id)

    def _canonical_of(self, item_id: str) -> str:
        seen = set()
        current = item_id
        while current not in seen:
            seen.add(current)
            row = self.conn.execute(
                "SELECT canonical_id FROM aliases WHERE alias_id = ?", (current,)
            ).fetchone()
            if row is None:
                return current
            current = row["canonical_id"]
        raise ReconcileError(f"Alias cycle detected at {item_id!r}.")

    def _item_row(self, item_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM items WHERE item_id = ?", (item_id,)
        ).fetchone()

    def resolve(self, item_id: str, *, _canonical: str | None = None) -> dict[str, Any]:
        """Return the final ownership of one source reference or item."""
        item_id = str(item_id)
        canonical = _canonical or self._canonical_of(item_id)
        row = self._item_row(canonical)
        alias_row = self._item_row(item_id)
        if row is None:
            # The alias may be known even when the canonical item has not been
            # seen yet; report it as retired so callers never count it twice.
            if alias_row is None:
                raise KeyError(item_id)
            return {
                "item_id": item_id,
                "canonical_id": canonical,
                "owner": canonical,
                "final_owner": canonical,
                "location": alias_row["location"],
                "canonical_location": None,
                "status": RETIRED,
                "active": False,
                "present": False,
                "retired": True,
                "reason": alias_row["reason"] or "migrated",
                "counted": False,
                "manifest_id": alias_row["manifest_id"],
                "generation": alias_row["generation"],
            }
        counted = item_id == canonical and row["status"] == ACTIVE
        retired = not counted
        return {
            "item_id": item_id,
            "canonical_id": canonical,
            "owner": canonical,
            "final_owner": canonical,
            "location": alias_row["location"] if alias_row is not None else row["location"],
            "canonical_location": row["location"],
            "status": ACTIVE if counted else (RETIRED if item_id != canonical else row["status"]),
            "active": counted,
            "present": counted,
            "retired": retired,
            "reason": None if counted else (row["reason"] or ("migrated" if item_id != canonical else None)),
            "counted": counted,
            "manifest_id": row["manifest_id"],
            "generation": row["generation"],
        }

    def list_items(self, *, include_retired: bool = False) -> list[dict[str, Any]]:
        """List canonical items that make up the current intake book."""
        rows = self.conn.execute(
            "SELECT item_id FROM items ORDER BY item_id"
        ).fetchall()
        out = []
        seen = set()
        for row in rows:
            item = self.resolve(row["item_id"])
            if item["canonical_id"] in seen:
                continue
            # A retired alias whose canonical never arrived must not appear in
            # the intake book as if it still existed.
            if not item["counted"] and not include_retired:
                continue
            seen.add(item["canonical_id"])
            out.append(item)
        return out

    def ownership(self, item_id: str | None = None) -> dict[str, Any] | list[dict[str, Any]]:
        """Report final ownership per source reference for operators.

        With an ``item_id`` only that reference is returned; without one every
        reference known to the ledger is returned.  Each row says which
        canonical item owns it, whether it is counted, and why it is retired.
        """
        if item_id is not None:
            return self.resolve(item_id)
        rows = self.conn.execute(
            "SELECT item_id FROM items ORDER BY item_id"
        ).fetchall()
        return [self.resolve(row["item_id"]) for row in rows]

    # ------------------------------------------------------------------
    # inventory pages and manifests
    # ------------------------------------------------------------------
    def begin_manifest(
        self,
        manifest_id: str,
        *,
        scope_prefix: str = "old/",
        covers_through: int | None = None,
    ) -> dict[str, Any]:
        manifest_id = str(manifest_id)
        row = self.conn.execute(
            "SELECT * FROM manifests WHERE manifest_id = ?", (manifest_id,)
        ).fetchone()
        if row is None:
            self.conn.execute(
                "INSERT INTO manifests(manifest_id, scope_prefix, state, "
                "coverage_declared, covers_through, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    manifest_id,
                    scope_prefix,
                    COLLECTING,
                    int(covers_through is not None),
                    covers_through,
                    _now(),
                ),
            )
            if covers_through is not None:
                self.conn.execute(
                    "INSERT INTO coverage(manifest_id, prefix, covers_through) "
                    "VALUES (?, ?, ?) ON CONFLICT(manifest_id, prefix) DO UPDATE "
                    "SET covers_through = excluded.covers_through",
                    (manifest_id, scope_prefix, covers_through),
                )
            self._journal(
                "manifest_started",
                manifest_id,
                {"scope_prefix": scope_prefix, "covers_through": covers_through},
            )
            self.conn.commit()
        return self.manifest_status(manifest_id)

    def declare_coverage(
        self, manifest_id: str, prefix: str, covers_through: int | None
    ) -> dict[str, Any]:
        """Record the coverage declaration that accompanies a full inventory."""
        self.begin_manifest(manifest_id)
        self.conn.execute(
            "INSERT INTO coverage(manifest_id, prefix, covers_through) VALUES (?, ?, ?) "
            "ON CONFLICT(manifest_id, prefix) DO UPDATE SET covers_through = excluded.covers_through",
            (str(manifest_id), prefix, covers_through),
        )
        self.conn.execute(
            "UPDATE manifests SET coverage_declared = 1, covers_through = ? "
            "WHERE manifest_id = ?",
            (covers_through, str(manifest_id)),
        )
        self._journal(
            "coverage_declared",
            str(manifest_id),
            {"prefix": prefix, "covers_through": covers_through},
        )
        self.conn.commit()
        return self.manifest_status(manifest_id)

    def add_page(
        self,
        manifest_id: str,
        page: InventoryPage | Mapping[str, Any] | int,
        items: Sequence[str] | None = None,
        *,
        next_page_token: str | None = None,
        is_last: bool | None = None,
    ) -> dict[str, Any]:
        """Add one listing page, preserving its continuation token.

        When the last page and a coverage declaration are present, and every
        page from 1 through the last page has arrived, the manifest is
        finalised and absence-based retirements become possible.
        """
        if isinstance(page, InventoryPage):
            page_obj = page
        elif isinstance(page, Mapping):
            page_obj = InventoryPage.from_mapping(page)
        else:
            page_obj = InventoryPage(
                page_no=int(page),
                items=list(items or []),
                next_page_token=next_page_token,
                is_last=is_last,
            )
        manifest_id = str(manifest_id)
        self.begin_manifest(manifest_id)
        row = self.conn.execute(
            "SELECT * FROM manifests WHERE manifest_id = ?", (manifest_id,)
        ).fetchone()
        if row["state"] == COMPLETE:
            existing = self._page_row(manifest_id, page_obj.page_no)
            if existing is not None and json.loads(existing["items"]) == list(page_obj.items):
                return self.manifest_status(manifest_id)
            raise ManifestConflict(
                f"Manifest {manifest_id!r} is already complete; page {page_obj.page_no} cannot change."
            )
        key = (manifest_id, page_obj.page_no)
        existing = self._page_row(*key)
        payload = list(page_obj.items)
        if existing is not None:
            if json.loads(existing["items"]) != payload:
                raise ManifestConflict(
                    f"Page {page_obj.page_no} of manifest {manifest_id!r} was already seen with different items."
                )
            if page_obj.last() and not existing["is_last"]:
                self.conn.execute(
                    "UPDATE manifest_pages SET is_last = 1, next_page_token = ? "
                    "WHERE manifest_id = ? AND page_no = ?",
                    (page_obj.next_page_token, manifest_id, page_obj.page_no),
                )
        else:
            self.conn.execute(
                "INSERT INTO manifest_pages(manifest_id, page_no, is_last, next_page_token, items) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    manifest_id,
                    page_obj.page_no,
                    int(page_obj.last()),
                    page_obj.next_page_token,
                    _json(payload),
                ),
            )
        for item in payload:
            self._restore_if_wrongly_absent(str(item))
            if self._item_row(str(item)) is None and self._canonical_of(str(item)) == str(item):
                self.conn.execute(
                    "INSERT INTO items(item_id, canonical_id, location, status, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        str(item),
                        str(item),
                        str(item).rsplit("/", 1)[0] + "/" if "/" in str(item) else None,
                        ACTIVE,
                        _now(),
                    ),
                )
        if page_obj.last():
            self.conn.execute(
                "UPDATE manifests SET last_page = ? WHERE manifest_id = ?",
                (page_obj.page_no, manifest_id),
            )
        self._journal(
            "page_observed",
            manifest_id,
            {
                "page_no": page_obj.page_no,
                "items": payload,
                "next_page_token": page_obj.next_page_token,
                "is_last": page_obj.last(),
            },
        )
        self.conn.commit()
        if self._is_ready(manifest_id):
            self.finalize_manifest(manifest_id)
        return self.manifest_status(manifest_id)

    def add_pages(
        self,
        manifest_id: str,
        pages: Iterable[InventoryPage | Mapping[str, Any]],
        *,
        covers_through: int | None = None,
        prefix: str | None = None,
    ) -> dict[str, Any]:
        pages = list(pages)
        if covers_through is not None:
            self.declare_coverage(manifest_id, prefix or "old/", covers_through)
        for page in pages:
            self.add_page(manifest_id, page)
        return self.manifest_status(manifest_id)

    def _page_row(self, manifest_id: str, page_no: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM manifest_pages WHERE manifest_id = ? AND page_no = ?",
            (manifest_id, page_no),
        ).fetchone()

    def _pages(self, manifest_id: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM manifest_pages WHERE manifest_id = ? ORDER BY page_no",
            (manifest_id,),
        ).fetchall()

    def _is_ready(self, manifest_id: str) -> bool:
        row = self.conn.execute(
            "SELECT * FROM manifests WHERE manifest_id = ?", (manifest_id,)
        ).fetchone()
        if row is None or row["state"] == COMPLETE or row["last_page"] is None:
            return False
        if not row["coverage_declared"]:
            return False
        pages = self._pages(manifest_id)
        numbers = {p["page_no"] for p in pages}
        return numbers == set(range(1, row["last_page"] + 1))

    def finalize_manifest(self, manifest_id: str) -> dict[str, Any]:
        """Finalise a truly complete manifest.

        Raises :class:`IncompleteManifestError` when pages are missing or the
        coverage declaration is absent.  This is what prevents a cached first
        page from retiring items.
        """
        manifest_id = str(manifest_id)
        row = self.conn.execute(
            "SELECT * FROM manifests WHERE manifest_id = ?", (manifest_id,)
        ).fetchone()
        if row is None:
            raise KeyError(manifest_id)
        if row["state"] == COMPLETE:
            return self.manifest_status(manifest_id)
        if row["last_page"] is None:
            raise IncompleteManifestError(
                f"Manifest {manifest_id!r} has no final page; absence is not proven."
            )
        expected = set(range(1, row["last_page"] + 1))
        pages = self._pages(manifest_id)
        numbers = {p["page_no"] for p in pages}
        if numbers != expected:
            missing = sorted(expected - numbers)
            raise IncompleteManifestError(
                f"Manifest {manifest_id!r} is missing pages {missing}; absence is not proven."
            )
        if not row["coverage_declared"]:
            raise IncompleteManifestError(
                f"Manifest {manifest_id!r} has no coverage declaration; absence is not proven."
            )

        coverage = self.conn.execute(
            "SELECT * FROM coverage WHERE manifest_id = ? ORDER BY prefix", (manifest_id,)
        ).fetchall()
        present = set()
        for page in pages:
            for item in json.loads(page["items"]):
                present.add(self._canonical_of(str(item)))

        # Reconcile ownership against the authoritative full inventory.
        for cov in coverage:
            prefix = cov["prefix"]
            rows = self.conn.execute(
                "SELECT * FROM items WHERE status = ? AND (location = ? OR location LIKE ?)",
                (ACTIVE, prefix, prefix.rstrip("/") + "/%"),
            ).fetchall()
            for item in rows:
                item_id = item["item_id"]
                if not self._in_prefix(item, prefix):
                    continue
                canonical = self._canonical_of(item_id)
                if canonical in present:
                    continue
                # The item's canonical target is present under the new prefix:
                # this is a migration, not an absence.
                if item["canonical_id"] != item_id:
                    self.conn.execute(
                        "UPDATE items SET status = ?, reason = 'migrated', manifest_id = ?, "
                        "updated_at = ? WHERE item_id = ?",
                        (RETIRED, manifest_id, _now(), item_id),
                    )
                    continue
                if self._has_effective_withdrawal(item_id):
                    continue
                self.conn.execute(
                    "UPDATE items SET status = ?, reason = 'absent', manifest_id = ?, "
                    "updated_at = ? WHERE item_id = ?",
                    (RETIRED, manifest_id, _now(), item_id),
                )
                self._journal(
                    "item_retired_absent",
                    item_id,
                    {"manifest_id": manifest_id, "prefix": prefix},
                )

        # A present item is active even if an earlier incomplete attempt
        # (or a stale cached page) had retired it.
        for canonical in present:
            item = self._item_row(canonical)
            if item is not None and item["status"] == RETIRED:
                self.conn.execute(
                    "UPDATE items SET status = ?, reason = NULL, manifest_id = NULL, "
                    "generation = generation + 1, updated_at = ? WHERE item_id = ?",
                    (ACTIVE, _now(), canonical),
                )

        watermark = max(
            (c["covers_through"] for c in coverage if c["covers_through"] is not None),
            default=None,
        )
        self.conn.execute(
            "UPDATE manifests SET state = ?, completed_at = ? WHERE manifest_id = ?",
            (COMPLETE, _now(), manifest_id),
        )
        self._mark_covered_notifications(manifest_id, coverage, present)
        if watermark is not None:
            current = self._meta("watermark")
            if current is None or watermark > int(current):
                self._set_meta("watermark", str(watermark))
        self._journal(
            "manifest_complete",
            manifest_id,
            {"pages": sorted(numbers), "watermark": watermark, "items": sorted(present)},
        )
        self.conn.commit()
        return self.manifest_status(manifest_id)

    def _has_effective_withdrawal(self, item_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM notifications WHERE kind = ? AND item_id = ? AND state = ? LIMIT 1",
            (WITHDRAW, item_id, EFFECTIVE),
        ).fetchone()
        return row is not None

    @staticmethod
    def _in_prefix(item: sqlite3.Row, prefix: str) -> bool:
        """Whether an item's source reference belongs to a directory prefix."""
        if item["location"] is not None:
            return _under(prefix, item["location"])
        return _under(prefix, item["item_id"])

    def _restore_if_wrongly_absent(self, item_id: str) -> None:
        row = self._item_row(item_id)
        if row is None or row["status"] != RETIRED or row["reason"] != "absent":
            return
        manifest_id = row["manifest_id"]
        valid = False
        if manifest_id:
            m = self.conn.execute(
                "SELECT state, coverage_declared FROM manifests WHERE manifest_id = ?",
                (manifest_id,),
            ).fetchone()
            valid = bool(m and m["state"] == COMPLETE and m["coverage_declared"])
        if not valid:
            self.conn.execute(
                "UPDATE items SET status = ?, reason = NULL, manifest_id = NULL, "
                "generation = generation + 1, updated_at = ? WHERE item_id = ?",
                (ACTIVE, _now(), item_id),
            )
            self._journal("item_restored", item_id, {"retired_by": manifest_id})

    def _mark_covered_notifications(
        self,
        manifest_id: str,
        coverage: Sequence[sqlite3.Row],
        present: set[str],
    ) -> None:
        """Mark conflicting notifications at or below coverage as superseded.

        A full inventory only supersedes notifications that disagree with what
        it proves.  A withdrawal of an item that is genuinely absent, or that
        was already effective and does not reappear, stays effective and keeps
        its original receipt.
        """
        for cov in coverage:
            if cov["covers_through"] is None:
                continue
            rows = self.conn.execute(
                "SELECT * FROM notifications WHERE sequence <= ? AND state != ?",
                (cov["covers_through"], COVERED),
            ).fetchall()
            for row in rows:
                if not _under(cov["prefix"], row["source_dir"]):
                    continue
                canonical = self._canonical_of(row["item_id"])
                item = self._item_row(canonical)
                is_present = canonical in present
                if row["kind"] == ADD and is_present:
                    # The full inventory agrees that the item exists; the
                    # notification need not be re-applied but is not a conflict.
                    continue
                if row["kind"] == ADD and not is_present:
                    # The full inventory is authoritative: the item is absent.
                    if item is not None and item["status"] == ACTIVE:
                        self.conn.execute(
                            "UPDATE items SET status = ?, reason = 'absent', manifest_id = ?, "
                            "updated_at = ? WHERE item_id = ?",
                            (RETIRED, manifest_id, _now(), canonical),
                        )
                if row["kind"] == WITHDRAW and not is_present:
                    # Absence confirms the withdrawal; nothing to supersede.
                    continue
                if row["kind"] == WITHDRAW and is_present and item is not None:
                    self.conn.execute(
                        "UPDATE items SET status = ?, reason = NULL, manifest_id = NULL, "
                        "generation = generation + 1, updated_at = ? WHERE item_id = ?",
                        (ACTIVE, _now(), canonical),
                    )
                self.conn.execute(
                    "UPDATE notifications SET state = ?, manifest_id = ?, "
                    "detail = COALESCE(detail, '') || ? WHERE notification_id = ?",
                    (
                        COVERED,
                        manifest_id,
                        f" covered_by={manifest_id}",
                        row["notification_id"],
                    ),
                )
                self.conn.execute(
                    "UPDATE receipts SET disposition = ?, effective = 0, manifest_id = ?, "
                    "detail = ? WHERE notification_id = ?",
                    (
                        "covered_by_full_manifest",
                        manifest_id,
                        f"Notification {row['notification_id']} is covered by confirmed full "
                        f"inventory {manifest_id} (up to sequence {cov['covers_through']}).",
                        row["notification_id"],
                    ),
                )
                self._journal(
                    "notification_covered",
                    row["notification_id"],
                    {"manifest_id": manifest_id, "covers_through": cov["covers_through"]},
                )

    def manifest_status(self, manifest_id: str) -> dict[str, Any]:
        manifest_id = str(manifest_id)
        row = self.conn.execute(
            "SELECT * FROM manifests WHERE manifest_id = ?", (manifest_id,)
        ).fetchone()
        if row is None:
            raise KeyError(manifest_id)
        pages = self._pages(manifest_id)
        numbers = [p["page_no"] for p in pages]
        coverage = [
            dict(c)
            for c in self.conn.execute(
                "SELECT prefix, covers_through FROM coverage WHERE manifest_id = ? ORDER BY prefix",
                (manifest_id,),
            )
        ]
        missing = []
        if row["last_page"] is not None:
            missing = sorted(set(range(1, row["last_page"] + 1)) - set(numbers))
        return {
            "manifest_id": manifest_id,
            "scope_prefix": row["scope_prefix"],
            "state": row["state"],
            "coverage_declared": bool(row["coverage_declared"]),
            "covers_through": row["covers_through"],
            "last_page": row["last_page"],
            "pages_seen": numbers,
            "missing_pages": missing,
            "complete": row["state"] == COMPLETE,
            "coverage": coverage,
        }

    # ------------------------------------------------------------------
    # notifications and receipts
    # ------------------------------------------------------------------
    def apply_notification(
        self,
        notification_id: str | int,
        *,
        kind: str,
        item_id: str,
        sequence: int,
        source_dir: str | None = None,
    ) -> dict[str, Any]:
        """Apply one notification idempotently and return its receipt."""
        notification_id = str(notification_id)
        action = _normalise_action(kind)
        with self.conn:
            return self._apply_notification_locked(
                notification_id=notification_id,
                action=action,
                item_id=str(item_id),
                sequence=int(sequence),
                source_dir=source_dir,
            )

    def _apply_notification_locked(
        self,
        *,
        notification_id: str,
        action: str,
        item_id: str,
        sequence: int,
        source_dir: str | None,
    ) -> dict[str, Any]:
        existing = self.conn.execute(
            "SELECT * FROM notifications WHERE notification_id = ?", (notification_id,)
        ).fetchone()
        if existing is not None:
            self.conn.execute(
                "UPDATE notifications SET replays = replays + 1 WHERE notification_id = ?",
                (notification_id,),
            )
            receipt = self.conn.execute(
                "SELECT * FROM receipts WHERE notification_id = ?", (notification_id,)
            ).fetchone()
            return {
                "notification_id": notification_id,
                "disposition": receipt["disposition"],
                "effective": bool(receipt["effective"]),
                "duplicate": True,
                "receipt_id": receipt["receipt_id"],
                "manifest_id": receipt["manifest_id"],
                "detail": receipt["detail"] + " Replay was ignored.",
            }

        covered, manifest_id = self._coverage_for(sequence, source_dir)
        if covered:
            disposition = "covered_by_full_manifest"
            detail = (
                f"Notification {notification_id} is covered by confirmed full inventory "
                f"{manifest_id}; no ledger change."
            )
            state = COVERED
            canonical = self._canonical_of(item_id)
            effective = False
        else:
            canonical = self._canonical_of(item_id)
            if action == ADD:
                self._apply_add(item_id, source_dir)
                disposition = EFFECTIVE
                detail = f"Notification {notification_id} added {item_id} from {source_dir or 'unknown'}."
                state = EFFECTIVE
                effective = True
            else:
                effective, detail = self._apply_withdraw(item_id, notification_id)
                disposition = EFFECTIVE if effective else ALREADY_EFFECTIVE
                state = EFFECTIVE if effective else ALREADY_EFFECTIVE

        receipt_id = f"receipt:{notification_id}"
        self.conn.execute(
            "INSERT INTO notifications(notification_id, sequence, kind, item_id, source_dir, "
            "state, manifest_id, replays, detail, applied_at) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
            (
                notification_id,
                sequence,
                action,
                item_id,
                source_dir,
                state,
                manifest_id if covered else None,
                detail,
                _now(),
            ),
        )
        self.conn.execute(
            "INSERT OR REPLACE INTO receipts(receipt_id, notification_id, disposition, effective, "
            "manifest_id, detail, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                receipt_id,
                notification_id,
                disposition,
                int(effective),
                manifest_id if covered else None,
                detail,
                _now(),
            ),
        )
        self._journal(
            "notification",
            notification_id,
            {
                "kind": action,
                "item_id": item_id,
                "sequence": sequence,
                "source_dir": source_dir,
                "disposition": disposition,
            },
        )
        return {
            "notification_id": notification_id,
            "item_id": item_id,
            "canonical_id": canonical,
            "kind": action,
            "sequence": sequence,
            "disposition": disposition,
            "effective": bool(effective),
            "duplicate": False,
            "receipt_id": receipt_id,
            "manifest_id": manifest_id if covered else None,
            "detail": detail,
        }

    def _apply_add(self, item_id: str, source_dir: str | None) -> None:
        row = self._item_row(item_id)
        canonical = self._canonical_of(item_id)
        if row is None:
            self.conn.execute(
                "INSERT INTO items(item_id, canonical_id, location, status, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (item_id, canonical, source_dir, ACTIVE, _now()),
            )
        else:
            self.conn.execute(
                "UPDATE items SET location = COALESCE(?, location), status = ?, reason = NULL, "
                "manifest_id = NULL, generation = generation + 1, updated_at = ? WHERE item_id = ?",
                (source_dir, ACTIVE, _now(), item_id),
            )
        self.conn.execute(
            "INSERT INTO intake_ledger(item_id, notification_id, event, created_at) "
            "VALUES (?, ?, 'add', ?)",
            (item_id, None, _now()),
        )

    def _apply_withdraw(self, item_id: str, notification_id: str) -> tuple[bool, str]:
        row = self._item_row(item_id)
        if row is not None and row["status"] == RETIRED:
            return (
                False,
                f"Notification {notification_id} is a replay of an already effective withdrawal; "
                "the item is counted once.",
            )
        canonical = self._canonical_of(item_id)
        if row is None:
            self.conn.execute(
                "INSERT INTO items(item_id, canonical_id, location, status, reason, updated_at) "
                "VALUES (?, ?, NULL, ?, 'withdrawal', ?)",
                (item_id, canonical, RETIRED, _now()),
            )
        else:
            self.conn.execute(
                "UPDATE items SET status = ?, reason = 'withdrawal', manifest_id = NULL, "
                "generation = generation + 1, updated_at = ? WHERE item_id = ?",
                (RETIRED, _now(), item_id),
            )
        self.conn.execute(
            "INSERT INTO intake_ledger(item_id, notification_id, event, created_at) "
            "VALUES (?, ?, 'withdraw', ?)",
            (item_id, notification_id, _now()),
        )
        return True, f"Notification {notification_id} withdrew {item_id}."

    def _coverage_for(self, sequence: int, source_dir: str | None) -> tuple[bool, str | None]:
        row = self.conn.execute(
            "SELECT c.manifest_id, c.prefix, c.covers_through FROM coverage c "
            "JOIN manifests m ON m.manifest_id = c.manifest_id "
            "WHERE m.state = ? AND c.covers_through IS NOT NULL AND c.covers_through >= ? "
            "ORDER BY c.covers_through DESC",
            (COMPLETE, sequence),
        ).fetchall()
        for cov in row:
            if _under(cov["prefix"], source_dir):
                return True, cov["manifest_id"]
        return False, None

    def receipt(self, notification_id: str | int) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM receipts WHERE notification_id = ?", (str(notification_id),)
        ).fetchone()
        if row is None:
            raise KeyError(notification_id)
        return dict(row)

    # ------------------------------------------------------------------
    # source replay and crash safety
    # ------------------------------------------------------------------
    def cursor(self, source: str) -> int:
        row = self.conn.execute(
            "SELECT position FROM source_cursor WHERE source = ?", (source,)
        ).fetchone()
        return 0 if row is None else int(row["position"])

    def ingest(
        self,
        source: str,
        notifications: Iterable[Mapping[str, Any]],
        *,
        crash_before_commit_at: int | None = None,
        on_commit: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> list[dict[str, Any]]:
        """Persist notifications from a source and advance its cursor atomically.

        Notifications are ordered by ``sequence``.  Anything at or below the
        persisted cursor is skipped because it was already committed.  Raising
        :class:`SimulatedCrash` before the cursor update rolls the whole
        notification back, so reopening the source redelivers it.
        """
        ordered = sorted(notifications, key=lambda n: int(n["sequence"]))
        out = []
        for notification in ordered:
            sequence = int(notification["sequence"])
            position = self.cursor(source)
            if sequence <= position:
                continue
            notification_id = str(
                notification.get("notification_id", notification.get("id", sequence))
            )
            try:
                with self.conn:
                    result = self._apply_notification_locked(
                        notification_id=notification_id,
                        action=_normalise_action(
                            str(notification.get("kind", notification.get("action", ADD)))
                        ),
                        item_id=str(notification.get("item_id", notification.get("item"))),
                        sequence=sequence,
                        source_dir=notification.get(
                            "source_dir", notification.get("directory", notification.get("dir"))
                        ),
                    )
                    if crash_before_commit_at == sequence:
                        raise SimulatedCrash(
                            f"Simulated process exit after reading notification {notification_id}."
                        )
                    self.conn.execute(
                        "INSERT INTO source_cursor(source, position) VALUES (?, ?) "
                        "ON CONFLICT(source) DO UPDATE SET position = excluded.position",
                        (source, sequence),
                    )
            except SimulatedCrash:
                raise
            else:
                out.append(result)
                if on_commit is not None:
                    on_commit(notification)
        return out

    # ------------------------------------------------------------------
    # operator view
    # ------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        """Return per-item ownership, full coverage ranges, and receipts."""
        coverage = [
            {
                **dict(row),
                "covers_from": None,
                "covered_by_full_manifest": row["state"] == COMPLETE,
            }
            for row in self.conn.execute(
                "SELECT c.manifest_id, c.prefix, c.covers_through, m.state, m.completed_at "
                "FROM coverage c JOIN manifests m ON m.manifest_id = c.manifest_id "
                "ORDER BY c.covers_through, c.manifest_id"
            )
        ]
        notifications = [
            dict(row)
            for row in self.conn.execute(
                "SELECT n.*, r.receipt_id, r.disposition, r.effective, r.detail AS receipt_detail "
                "FROM notifications n LEFT JOIN receipts r "
                "ON r.notification_id = n.notification_id ORDER BY n.sequence, n.notification_id"
            )
        ]
        for notification in notifications:
            notification["status"] = notification["disposition"]
            notification["covered_by_full_manifest"] = (
                notification["disposition"] == "covered_by_full_manifest"
            )
        items = self.ownership()
        return {
            "items": items,
            "counted_items": [item["item_id"] for item in self.list_items()],
            "coverage": coverage,
            "watermark": int(self._meta("watermark")) if self._meta("watermark") else None,
            "notifications": notifications,
        }


# Backwards-friendly aliases for callers that model this as a ledger or as part
# of the inventory-report subsystem.
Reconciler = DeliveryReconciler
DeliveryLedger = DeliveryReconciler
InventoryReconciler = DeliveryReconciler


# ----------------------------------------------------------------------
# command line
# ----------------------------------------------------------------------
def _load_pages(values: Sequence[str]) -> list[InventoryPage]:
    pages = []
    for value in values:
        page = json.loads(value)
        pages.append(InventoryPage.from_mapping(page))
    return pages


def _parse_items(value: str) -> list[str]:
    if value.startswith("["):
        return [str(item) for item in json.loads(value)]
    return [item for item in value.split(",") if item]


def _cmd_demo(args: argparse.Namespace) -> int:
    """Run the narrative scenario end-to-end and print the operator view."""
    db = Path(args.db)
    if db.exists():
        db.unlink()
    with DeliveryReconciler(db) as rec:
        rec.register_item("current/A1", location="current/")
        rec.declare_identity("old/A1", "current/A1", alias_location="old/")
        rec.register_item("old/A3", location="old/")
        rec.register_item("old/A5", location="old/")

        rec.add_page(
            "full-1",
            InventoryPage(1, ["current/A1"], next_page_token="page-2"),
            next_page_token="page-2",
        )
        rec.add_page("full-1", InventoryPage(2, ["old/A3"], is_last=True))

        # A2 is retired by its own withdrawal even while pages are missing.
        rec.apply_notification("A2", kind=WITHDRAW, item_id="old/A2", sequence=40, source_dir="old/")
        # Notification 41 is replayed from the old directory before coverage.
        rec.apply_notification("41", kind=WITHDRAW, item_id="old/A3", sequence=41, source_dir="old/")
        rec.declare_coverage("full-1", "old/", 41)
        rec.finalize_manifest("full-1")

        # A later notification adds A4.
        rec.apply_notification("42", kind=ADD, item_id="A4", sequence=42, source_dir="current/")
        view = rec.status()
    print(json.dumps(view, ensure_ascii=False, indent=2))
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="GCS delivery reconciliation ledger")
    parser.add_argument("--db", default="delivery-reconcile.sqlite3", help="ledger database")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="run the delivery reconciliation scenario")
    sub.add_parser("status", help="print items, coverage and receipts")

    resolve = sub.add_parser("resolve", help="show the final ownership of an item")
    resolve.add_argument("item")

    register = sub.add_parser("register", help="register an item as present")
    register.add_argument("item")
    register.add_argument("--location")

    migrate = sub.add_parser("migrate", help="declare two references to be the same item")
    migrate.add_argument("alias")
    migrate.add_argument("canonical")
    migrate.add_argument("--alias-location")
    migrate.add_argument("--canonical-location")

    page = sub.add_parser("page", help="add one inventory page")
    page.add_argument("manifest")
    page.add_argument("page_no", type=int)
    page.add_argument("--items", required=True)
    page.add_argument("--next-page-token")
    page.add_argument("--last", action="store_true")
    page.add_argument("--scope-prefix", default="old/")
    page.add_argument("--covers-through", type=int)

    notify = sub.add_parser("notify", help="apply one notification")
    notify.add_argument("notification")
    notify.add_argument("--kind", required=True, choices=[ADD, WITHDRAW])
    notify.add_argument("--item", required=True)
    notify.add_argument("--sequence", type=int, required=True)
    notify.add_argument("--source-dir")

    full = sub.add_parser("full", help="ingest a complete inventory and finalise it")
    full.add_argument("manifest")
    full.add_argument("--pages", nargs="+", required=True, help="JSON page objects")
    full.add_argument("--covers-through", type=int, required=True)
    full.add_argument("--prefix", default="old/")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "demo":
        return _cmd_demo(args)

    with DeliveryReconciler(args.db) as rec:
        if args.command == "status":
            print(json.dumps(rec.status(), ensure_ascii=False, indent=2))
        elif args.command == "resolve":
            print(json.dumps(rec.resolve(args.item), ensure_ascii=False, indent=2))
        elif args.command == "register":
            print(
                json.dumps(
                    rec.register_item(args.item, location=args.location),
                    ensure_ascii=False,
                    indent=2,
                )
            )
        elif args.command == "migrate":
            print(
                json.dumps(
                    rec.declare_identity(
                        args.alias,
                        args.canonical,
                        alias_location=args.alias_location,
                        canonical_location=args.canonical_location,
                    ),
                    ensure_ascii=False,
                    indent=2,
                )
            )
        elif args.command == "page":
            rec.begin_manifest(
                args.manifest,
                scope_prefix=args.scope_prefix,
                covers_through=args.covers_through,
            )
            if args.covers_through is not None:
                rec.declare_coverage(args.manifest, args.scope_prefix, args.covers_through)
            print(
                json.dumps(
                    rec.add_page(
                        args.manifest,
                        InventoryPage(
                            args.page_no,
                            _parse_items(args.items),
                            next_page_token=args.next_page_token,
                            is_last=args.last,
                        ),
                    ),
                    ensure_ascii=False,
                    indent=2,
                )
            )
        elif args.command == "notify":
            print(
                json.dumps(
                    rec.apply_notification(
                        args.notification,
                        kind=args.kind,
                        item_id=args.item,
                        sequence=args.sequence,
                        source_dir=args.source_dir,
                    ),
                    ensure_ascii=False,
                    indent=2,
                )
            )
        elif args.command == "full":
            pages = _load_pages(args.pages)
            print(
                json.dumps(
                    rec.add_pages(
                        args.manifest,
                        pages,
                        covers_through=args.covers_through,
                        prefix=args.prefix,
                    ),
                    ensure_ascii=False,
                    indent=2,
                )
            )
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
