"""Durable confirmation ledger for a two-route subscription handover.

The ledger keeps three kinds of facts apart:

* **route deliveries** -- every real transport hand-off, keyed by
  ``(route, signature)``.  Two routes may deliver the same business
  revision and both deliveries stay visible.
* **business settlements** -- one row per ``(party, version)``.  A route
  delivery is not a settlement; settling is what the business receiver
  actually accepted, and it happens at most once per revision.
* **coverage manifests** -- full snapshots that declare which revisions
  are already accounted for.  A manifest is a *per party* barrier, never a
  global switch: revisions above the covered bound, and revisions of a
  party the manifest does not mention, remain deliverable.

Coverage and retraction are deliberately unrelated to acknowledgements.
An ACK only records that the transport finished with a signature.  A
revision leaves the current result only when a later manifest explicitly
retracts it.

Nothing here knows about AMQP or Redis; the ledger only needs a route
name and the transport signature carried by each delivery.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Iterator, Mapping

__all__ = [
    'ACKED',
    'COVERED',
    'DUPLICATE',
    'RETRACTED',
    'SETTLED',
    'CoverageManifest',
    'Delivery',
    'HandoverLedger',
    'ManifestConflict',
    'Outcome',
    'Position',
    'Retraction',
    'Route',
    'Settlement',
    'SignatureConflict',
    'StaleManifest',
]

#: The legacy subscription being drained during the transition.
OLD = 'old'
#: The replacement subscription.
NEW = 'new'


class Route(str, Enum):
    """A subscription route taking part in the handover."""

    OLD = OLD
    NEW = NEW


class Outcome(str, Enum):
    """How a received item was treated."""

    #: The business revision was accepted for the first time.
    SETTLED = 'settled'
    #: The same business revision was already settled; the route receipt
    #: is still recorded but nothing is delivered a second time.
    DUPLICATE = 'duplicate'
    #: The item falls inside a full manifest's coverage, so it is already
    #: accounted for and needs no business delivery.
    COVERED = 'covered'
    #: A later manifest explicitly retracted this revision.
    RETRACTED = 'retracted'


SETTLED = Outcome.SETTLED
DUPLICATE = Outcome.DUPLICATE
COVERED = Outcome.COVERED
RETRACTED = Outcome.RETRACTED
ACKED = 'acked'


class HandoverError(Exception):
    """Base class for handover errors."""


class SignatureConflict(HandoverError):
    """The same transport signature arrived for a different revision."""


class ManifestConflict(HandoverError):
    """A revision was reused for a different manifest."""


class StaleManifest(HandoverError):
    """A manifest older than the applied one was submitted."""


@dataclass(frozen=True)
class Delivery:
    """One real transport hand-off, whichever route carried it."""

    delivery_id: int
    route: str
    signature: str
    party: str
    version: int
    payload: Any
    received_at: str


@dataclass(frozen=True)
class Settlement:
    """A business revision accepted exactly once."""

    party: str
    version: int
    delivery_id: int
    settled_at: str
    withdrawn_at: str | None = None
    withdrawn_by: str | None = None

    @property
    def active(self) -> bool:
        return self.withdrawn_at is None


@dataclass(frozen=True)
class Retraction:
    """An explicit withdrawal declared by a coverage manifest."""

    manifest_id: str
    revision: int
    party: str
    version: int
    declared_at: str


@dataclass(frozen=True)
class Position:
    """A confirmed route position and the range it closes.

    ``range_start`` is the previously confirmed signature (exclusive) and
    ``range_end`` is this position's signature (inclusive).  ``delivery_id``
    ties the position back to the actual incoming item.
    """

    position_id: int
    route: str
    signature: str
    previous_signature: str | None
    range_start: str | None
    range_end: str
    party: str
    version: int
    delivery_id: int
    confirmed_at: str


@dataclass(frozen=True)
class CoverageManifest:
    """A full snapshot declaring what each party has already covered.

    ``covered`` maps a party to the highest version the snapshot includes.
    ``retracted`` lists versions the snapshot explicitly withdraws; a party
    that is absent from both maps is simply not covered.
    """

    manifest_id: str
    revision: int
    covered: Mapping[str, int] = field(default_factory=dict)
    retracted: Mapping[str, tuple[int, ...]] = field(default_factory=dict)
    received_at: str | None = None

    def normalized(self) -> 'CoverageManifest':
        covered = {str(k): int(v) for k, v in self.covered.items()}
        retracted = {
            str(k): tuple(sorted(int(v) for v in versions))
            for k, versions in self.retracted.items()
        }
        return CoverageManifest(
            manifest_id=self.manifest_id,
            revision=int(self.revision),
            covered=covered,
            retracted=retracted,
            received_at=self.received_at,
        )


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _json_loads(value: str | None) -> Any:
    return None if value is None else json.loads(value)


class HandoverLedger:
    """SQLite-backed confirmation ledger.

    Pass a filesystem path to survive a restart, or ``:memory:`` for a
    throw-away ledger.  Re-opening the same path is what makes transport
    signatures registered before a crash still queryable afterwards.
    """

    _SCHEMA = """
    CREATE TABLE IF NOT EXISTS manifests (
        manifest_id TEXT PRIMARY KEY,
        revision INTEGER NOT NULL UNIQUE,
        received_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS coverage_entries (
        manifest_id TEXT NOT NULL REFERENCES manifests(manifest_id),
        party TEXT NOT NULL,
        through_version INTEGER NOT NULL,
        PRIMARY KEY (manifest_id, party)
    );
    CREATE TABLE IF NOT EXISTS coverage_retractions (
        manifest_id TEXT NOT NULL REFERENCES manifests(manifest_id),
        party TEXT NOT NULL,
        version INTEGER NOT NULL,
        declared_at TEXT NOT NULL,
        PRIMARY KEY (manifest_id, party, version)
    );
    CREATE TABLE IF NOT EXISTS route_deliveries (
        delivery_id INTEGER PRIMARY KEY AUTOINCREMENT,
        route TEXT NOT NULL CHECK (route IN ('old', 'new')),
        signature TEXT NOT NULL,
        party TEXT NOT NULL,
        version INTEGER NOT NULL,
        payload TEXT,
        received_at TEXT NOT NULL,
        UNIQUE (route, signature)
    );
    CREATE TABLE IF NOT EXISTS business_settlements (
        party TEXT NOT NULL,
        version INTEGER NOT NULL,
        delivery_id INTEGER NOT NULL
            REFERENCES route_deliveries(delivery_id),
        settled_at TEXT NOT NULL,
        withdrawn_at TEXT,
        withdrawn_by TEXT,
        PRIMARY KEY (party, version)
    );
    CREATE TABLE IF NOT EXISTS route_positions (
        position_id INTEGER PRIMARY KEY AUTOINCREMENT,
        route TEXT NOT NULL,
        signature TEXT NOT NULL,
        previous_signature TEXT,
        range_start TEXT,
        range_end TEXT NOT NULL,
        party TEXT NOT NULL,
        version INTEGER NOT NULL,
        delivery_id INTEGER NOT NULL
            REFERENCES route_deliveries(delivery_id),
        confirmed_at TEXT NOT NULL,
        UNIQUE (route, signature)
    );
    CREATE TABLE IF NOT EXISTS acknowledgements (
        route TEXT NOT NULL,
        signature TEXT NOT NULL,
        acked_at TEXT NOT NULL,
        PRIMARY KEY (route, signature)
    );
    """

    def __init__(self, path: str = ':memory:') -> None:
        self.path = str(path)
        # Autocommit: every recorded signature is durable immediately, so a
        # crash can lose at most the item being processed, never a fact the
        # caller already saw confirmed.  Multi-statement work (applying a
        # manifest) opens its own explicit transaction.
        self._conn = sqlite3.connect(self.path, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute('PRAGMA foreign_keys = ON')
        self._conn.executescript(self._SCHEMA)

    # -- lifecycle ---------------------------------------------------
    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> 'HandoverLedger':
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    # -- helpers -----------------------------------------------------
    @staticmethod
    def _delivery(row: sqlite3.Row) -> Delivery:
        return Delivery(
            delivery_id=row['delivery_id'],
            route=row['route'],
            signature=row['signature'],
            party=row['party'],
            version=row['version'],
            payload=_json_loads(row['payload']),
            received_at=row['received_at'],
        )

    @staticmethod
    def _settlement(row: sqlite3.Row) -> Settlement:
        return Settlement(
            party=row['party'],
            version=row['version'],
            delivery_id=row['delivery_id'],
            settled_at=row['settled_at'],
            withdrawn_at=row['withdrawn_at'],
            withdrawn_by=row['withdrawn_by'],
        )

    # -- route deliveries --------------------------------------------
    def delivery(self, route: str, signature: str) -> Delivery | None:
        """Return the recorded delivery for a transport signature."""
        route = Route(route).value
        row = self._conn.execute(
            'SELECT * FROM route_deliveries '
            'WHERE route = ? AND signature = ?',
            (route, signature),
        ).fetchone()
        return None if row is None else self._delivery(row)

    def add_delivery(
        self,
        route: str,
        signature: str,
        party: str,
        version: int,
        payload: Any = None,
        received_at: str | None = None,
    ) -> tuple[Delivery, bool]:
        """Record a route delivery; return the row and whether it is new.

        Replaying the same signature is a no-op.  Reusing a signature for a
        different party or version is rejected instead of silently
        rewriting history.
        """
        route = Route(route).value
        existing = self.delivery(route, signature)
        if existing is not None:
            if (existing.party, existing.version) != (party, version):
                raise SignatureConflict(
                    f'{route} signature {signature!r} already belongs to '
                    f'{existing.party} v{existing.version}, not '
                    f'{party} v{version}')
            return existing, False
        at = received_at or _utcnow()
        # Both intake ports may run at once; let the UNIQUE constraint pick
        # the winner instead of failing the losing writer.
        cursor = self._conn.execute(
            'INSERT OR IGNORE INTO route_deliveries '
            '(route, signature, party, version, payload, received_at) '
            'VALUES (?, ?, ?, ?, ?, ?)',
            (route, signature, party, version, _json_dumps(payload), at),
        )
        row = self._conn.execute(
            'SELECT * FROM route_deliveries WHERE route = ? AND signature = ?',
            (route, signature),
        ).fetchone()
        recorded = self._delivery(row)
        if (recorded.party, recorded.version) != (party, version):
            raise SignatureConflict(
                f'{route} signature {signature!r} already belongs to '
                f'{recorded.party} v{recorded.version}, not '
                f'{party} v{version}')
        return recorded, cursor.rowcount == 1

    def deliveries(self, route: str | None = None) -> list[Delivery]:
        """Return route deliveries in arrival order."""
        if route is None:
            rows = self._conn.execute(
                'SELECT * FROM route_deliveries ORDER BY delivery_id',
            ).fetchall()
        else:
            rows = self._conn.execute(
                'SELECT * FROM route_deliveries WHERE route = ? '
                'ORDER BY delivery_id',
                (Route(route).value,),
            ).fetchall()
        return [self._delivery(row) for row in rows]

    # -- business settlements ----------------------------------------
    def settlement(self, party: str, version: int) -> Settlement | None:
        row = self._conn.execute(
            'SELECT * FROM business_settlements '
            'WHERE party = ? AND version = ?',
            (party, version),
        ).fetchone()
        return None if row is None else self._settlement(row)

    def settle(
        self,
        party: str,
        version: int,
        delivery_id: int,
        settled_at: str | None = None,
    ) -> tuple[Settlement, bool]:
        """Settle a revision once; a second call returns the first row."""
        existing = self.settlement(party, version)
        if existing is not None:
            return existing, False
        at = settled_at or _utcnow()
        cursor = self._conn.execute(
            'INSERT OR IGNORE INTO business_settlements '
            '(party, version, delivery_id, settled_at) '
            'VALUES (?, ?, ?, ?)',
            (party, version, delivery_id, at),
        )
        return self.settlement(party, version), cursor.rowcount == 1

    def settlements(self) -> list[Settlement]:
        rows = self._conn.execute(
            'SELECT * FROM business_settlements ORDER BY party, version',
        ).fetchall()
        return [self._settlement(row) for row in rows]

    def withdraw(
        self,
        party: str,
        version: int,
        manifest_id: str,
        withdrawn_at: str | None = None,
    ) -> bool:
        """Mark an existing settlement withdrawn by an explicit manifest.

        The settlement row is kept for history; it only drops out of the
        current result.  Returns whether anything changed.
        """
        existing = self.settlement(party, version)
        if existing is None or not existing.active:
            return False
        self._conn.execute(
            'UPDATE business_settlements '
            'SET withdrawn_at = ?, withdrawn_by = ? '
            'WHERE party = ? AND version = ?',
            (withdrawn_at or _utcnow(), manifest_id, party, version),
        )
        return True

    def selection(self, party: str) -> dict[str, Any] | None:
        """Return the current revision for *party* and its source delivery."""
        rows = self._conn.execute(
            'SELECT s.party, s.version, s.settled_at, '
            '       d.delivery_id, d.route, d.signature, d.payload '
            'FROM business_settlements s '
            'JOIN route_deliveries d '
            '  ON d.delivery_id = s.delivery_id '
            'WHERE s.party = ? AND s.withdrawn_at IS NULL '
            'ORDER BY s.version DESC LIMIT 1',
            (party,),
        ).fetchall()
        return None if not rows else self._selection_row(rows[0])

    @staticmethod
    def _selection_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            'party': row['party'],
            'version': row['version'],
            'settled_at': row['settled_at'],
            'delivery_id': row['delivery_id'],
            'route': row['route'],
            'signature': row['signature'],
            'payload': _json_loads(row['payload']),
        }

    def current_result(self) -> dict[str, dict[str, Any]]:
        """Return every party's selected revision, keyed by party."""
        rows = self._conn.execute(
            'SELECT s.party, s.version, s.settled_at, '
            '       d.delivery_id, d.route, d.signature, d.payload '
            'FROM business_settlements s '
            'JOIN route_deliveries d '
            '  ON d.delivery_id = s.delivery_id '
            'WHERE s.withdrawn_at IS NULL '
            '  AND s.version = ('
            '      SELECT MAX(s2.version) FROM business_settlements s2 '
            '      WHERE s2.party = s.party AND s2.withdrawn_at IS NULL) '
            'ORDER BY s.party',
        ).fetchall()
        return {row['party']: self._selection_row(row) for row in rows}

    # -- coverage manifests ------------------------------------------
    def latest_manifest(self) -> CoverageManifest | None:
        row = self._conn.execute(
            'SELECT * FROM manifests ORDER BY revision DESC LIMIT 1',
        ).fetchone()
        return None if row is None else self._load_manifest(row)

    def manifest(self, revision: int) -> CoverageManifest | None:
        row = self._conn.execute(
            'SELECT * FROM manifests WHERE revision = ?', (revision,),
        ).fetchone()
        return None if row is None else self._load_manifest(row)

    def _load_manifest(self, row: sqlite3.Row) -> CoverageManifest:
        entries = self._conn.execute(
            'SELECT party, through_version FROM coverage_entries '
            'WHERE manifest_id = ?',
            (row['manifest_id'],),
        ).fetchall()
        retracted: dict[str, list[int]] = {}
        for retraction in self._conn.execute(
            'SELECT party, version FROM coverage_retractions '
            'WHERE manifest_id = ?',
            (row['manifest_id'],),
        ).fetchall():
            retracted.setdefault(retraction['party'], []).append(
                retraction['version'])
        return CoverageManifest(
            manifest_id=row['manifest_id'],
            revision=row['revision'],
            covered={e['party']: e['through_version'] for e in entries},
            retracted={p: tuple(sorted(v)) for p, v in retracted.items()},
            received_at=row['received_at'],
        )

    def apply_manifest(
        self,
        manifest: CoverageManifest,
        received_at: str | None = None,
    ) -> CoverageManifest:
        """Apply a full coverage manifest.

        Replaying an identical revision is a no-op.  A different manifest
        reusing a known revision, or a manifest older than the applied one,
        is rejected rather than rewriting history.
        """
        manifest = manifest.normalized()
        if not manifest.manifest_id:
            raise ValueError('manifest_id must not be empty')
        if manifest.revision < 1:
            raise ValueError('manifest revision must be positive')
        stored = self.manifest(manifest.revision)
        if stored is not None:
            if (stored.covered, stored.retracted) == (
                    manifest.covered, manifest.retracted):
                return stored
            raise ManifestConflict(
                f'manifest revision {manifest.revision} already applied '
                f'with different contents')
        latest = self.latest_manifest()
        if latest is not None and manifest.revision < latest.revision:
            raise StaleManifest(
                f'manifest revision {manifest.revision} is older than the '
                f'applied revision {latest.revision}')
        at = received_at or _utcnow()
        self._conn.execute('BEGIN IMMEDIATE')
        try:
            self._conn.execute(
                'INSERT INTO manifests (manifest_id, revision, received_at) '
                'VALUES (?, ?, ?)',
                (manifest.manifest_id, manifest.revision, at),
            )
            for party, through in manifest.covered.items():
                self._conn.execute(
                    'INSERT INTO coverage_entries '
                    '(manifest_id, party, through_version) VALUES (?, ?, ?)',
                    (manifest.manifest_id, party, through),
                )
            for party, versions in manifest.retracted.items():
                for version in versions:
                    self._conn.execute(
                        'INSERT INTO coverage_retractions '
                        '(manifest_id, party, version, declared_at) '
                        'VALUES (?, ?, ?, ?)',
                        (manifest.manifest_id, party, version, at),
                    )
                    # Only an explicit retraction removes a revision from
                    # the current result; an ACK never does.
                    self.withdraw(party, version, manifest.manifest_id, at)
        except BaseException:
            self._conn.execute('ROLLBACK')
            raise
        self._conn.execute('COMMIT')
        return self._load_manifest(self._conn.execute(
            'SELECT * FROM manifests WHERE revision = ?',
            (manifest.revision,),
        ).fetchone())

    def coverage_bound(self, party: str) -> int | None:
        """Return the highest version the latest manifest covers for a party."""
        manifest = self.latest_manifest()
        if manifest is None:
            return None
        return manifest.covered.get(party)

    def covered(self, party: str, version: int) -> bool:
        """Whether the latest manifest already accounts for this revision."""
        bound = self.coverage_bound(party)
        return bound is not None and version <= bound

    def is_retracted(self, party: str, version: int) -> bool:
        row = self._conn.execute(
            'SELECT 1 FROM coverage_retractions '
            'WHERE party = ? AND version = ? LIMIT 1',
            (party, version),
        ).fetchone()
        return row is not None

    def retractions(self) -> list[Retraction]:
        rows = self._conn.execute(
            'SELECT r.*, m.revision FROM coverage_retractions r '
            'JOIN manifests m ON m.manifest_id = r.manifest_id '
            'ORDER BY m.revision, r.party, r.version',
        ).fetchall()
        return [
            Retraction(
                manifest_id=row['manifest_id'],
                revision=row['revision'],
                party=row['party'],
                version=row['version'],
                declared_at=row['declared_at'],
            )
            for row in rows
        ]

    # -- route positions ---------------------------------------------
    def record_position(
        self,
        delivery: Delivery,
        confirmed_at: str | None = None,
    ) -> Position:
        """Confirm the route's position after a delivery.

        The range starts just after the previously confirmed signature and
        ends at this one.  Confirming the same signature twice is a no-op.
        """
        existing = self._conn.execute(
            'SELECT * FROM route_positions WHERE route = ? AND signature = ?',
            (delivery.route, delivery.signature),
        ).fetchone()
        if existing is not None:
            return self._position(existing)
        previous = self._conn.execute(
            'SELECT signature FROM route_positions WHERE route = ? '
            'ORDER BY position_id DESC LIMIT 1',
            (delivery.route,),
        ).fetchone()
        previous_signature = None if previous is None else previous['signature']
        at = confirmed_at or delivery.received_at
        self._conn.execute(
            'INSERT INTO route_positions '
            '(route, signature, previous_signature, range_start, range_end, '
            ' party, version, delivery_id, confirmed_at) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (delivery.route, delivery.signature, previous_signature,
             previous_signature, delivery.signature, delivery.party,
             delivery.version, delivery.delivery_id, at),
        )
        row = self._conn.execute(
            'SELECT * FROM route_positions WHERE route = ? AND signature = ?',
            (delivery.route, delivery.signature),
        ).fetchone()
        return self._position(row)

    @staticmethod
    def _position(row: sqlite3.Row) -> Position:
        return Position(
            position_id=row['position_id'],
            route=row['route'],
            signature=row['signature'],
            previous_signature=row['previous_signature'],
            range_start=row['range_start'],
            range_end=row['range_end'],
            party=row['party'],
            version=row['version'],
            delivery_id=row['delivery_id'],
            confirmed_at=row['confirmed_at'],
        )

    def positions(self, route: str | None = None) -> list[Position]:
        """Return confirmed positions, oldest first."""
        if route is None:
            rows = self._conn.execute(
                'SELECT * FROM route_positions ORDER BY position_id',
            ).fetchall()
        else:
            rows = self._conn.execute(
                'SELECT * FROM route_positions WHERE route = ? '
                'ORDER BY position_id',
                (Route(route).value,),
            ).fetchall()
        return [self._position(row) for row in rows]

    # -- acknowledgements --------------------------------------------
    def ack(
        self,
        route: str,
        signature: str,
        acked_at: str | None = None,
    ) -> dict[str, Any]:
        """Record a transport acknowledgement.

        An ACK says the transport is done with a signature.  It never
        settles, covers, or retracts a revision.
        """
        route = Route(route).value
        at = acked_at or _utcnow()
        self._conn.execute(
            'INSERT OR IGNORE INTO acknowledgements '
            '(route, signature, acked_at) VALUES (?, ?, ?)',
            (route, signature, at),
        )
        row = self._conn.execute(
            'SELECT * FROM acknowledgements '
            'WHERE route = ? AND signature = ?',
            (route, signature),
        ).fetchone()
        return dict(row)

    def acknowledgements(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            'SELECT * FROM acknowledgements ORDER BY route, signature',
        ).fetchall()
        return [dict(row) for row in rows]

    # -- reporting ---------------------------------------------------
    def manifest_history(self) -> list[CoverageManifest]:
        rows = self._conn.execute(
            'SELECT * FROM manifests ORDER BY revision',
        ).fetchall()
        return [self._load_manifest(row) for row in rows]

    def statement(self) -> dict[str, Any]:
        """Return the whole confirmation account as plain data."""
        manifests = self.manifest_history()
        return {
            'intake': {route.value: True for route in Route},
            'manifests': [
                {
                    'manifest_id': manifest.manifest_id,
                    'revision': manifest.revision,
                    'covered': dict(manifest.covered),
                    'retracted': {
                        party: list(versions)
                        for party, versions in manifest.retracted.items()
                    },
                    'received_at': manifest.received_at,
                }
                for manifest in manifests
            ],
            'route_deliveries': [
                {
                    'delivery_id': delivery.delivery_id,
                    'route': delivery.route,
                    'signature': delivery.signature,
                    'party': delivery.party,
                    'version': delivery.version,
                    'payload': delivery.payload,
                    'received_at': delivery.received_at,
                }
                for delivery in self.deliveries()
            ],
            'business_settlements': [
                {
                    'party': settlement.party,
                    'version': settlement.version,
                    'delivery_id': settlement.delivery_id,
                    'settled_at': settlement.settled_at,
                    'withdrawn_at': settlement.withdrawn_at,
                    'withdrawn_by': settlement.withdrawn_by,
                }
                for settlement in self.settlements()
            ],
            'current_result': self.current_result(),
            'checkpoints': {
                route.value: [
                    {
                        'position_id': position.position_id,
                        'signature': position.signature,
                        'range_start': position.range_start,
                        'range_end': position.range_end,
                        'party': position.party,
                        'version': position.version,
                        'delivery_id': position.delivery_id,
                        'confirmed_at': position.confirmed_at,
                    }
                    for position in self.positions(route.value)
                ]
                for route in Route
            },
            'acknowledgements': self.acknowledgements(),
            'retractions': [
                {
                    'manifest_id': retraction.manifest_id,
                    'revision': retraction.revision,
                    'party': retraction.party,
                    'version': retraction.version,
                    'declared_at': retraction.declared_at,
                }
                for retraction in self.retractions()
            ],
        }

    def iter_settlements(self) -> Iterator[Settlement]:
        yield from self.settlements()
