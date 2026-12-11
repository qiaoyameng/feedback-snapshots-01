"""Append-only, revision-aware daily settlement ledger.

Business day records when a ticket belongs.  ``source_revision`` records which
version of an account is authoritative.  The ledger therefore never uses a
business-day high-water mark to decide adoption: a legal correction for an
earlier business day still wins when its revision is newer.

A source position is a per-region resume cursor.  It is advanced only after the
event is durable.  Publication is tracked separately, so a crash after posting
but before acknowledging progress resumes into exactly one new close rather
than replaying the same close or publishing two.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence

from .util import canonical, digest, json_loads, utcnow


EVENT_KINDS = frozenset({"balance", "manifest", "withdrawal"})


class SourceEventError(ValueError):
    """Raised when a source event cannot be accepted by the ledger."""


class SimulatedCrash(RuntimeError):
    """Used only by the recovery test hook to model a process stop."""


def _as_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SourceEventError(f"{field_name} must be an integer")
    return value


@dataclass(frozen=True)
class SourceEvent:
    """One item from a regional source stream.

    Balance corrections carry ``account`` and ``quantity``.  A complete
    manifest carries ``covered_accounts`` (an empty tuple means the region was
    completely empty).  Withdrawals carry ``account``, ``quantity``,
    ``issued_region`` and an optional ``ticket_ref``.
    """

    source_region: str
    source_position: int
    source_revision: int
    kind: str
    business_day: int
    account: Optional[str] = None
    quantity: Optional[int] = None
    covered_accounts: Sequence[str] = field(default_factory=tuple)
    issued_region: Optional[str] = None
    ticket_ref: Optional[str] = None

    def validate(self) -> None:
        if not self.source_region:
            raise SourceEventError("source_region is required")
        if self.kind not in EVENT_KINDS:
            raise SourceEventError(f"unsupported event kind: {self.kind!r}")
        _as_int(self.source_position, "source_position")
        _as_int(self.source_revision, "source_revision")
        _as_int(self.business_day, "business_day")
        if self.source_position < 1:
            raise SourceEventError("source_position must be positive")
        if self.source_revision < 1:
            raise SourceEventError("source_revision must be positive")
        if not 1 <= self.business_day <= 31:
            raise SourceEventError("business_day must be in 1..31")

        if self.kind == "manifest":
            if self.account is not None or self.quantity is not None:
                raise SourceEventError("a manifest cannot carry an account value")
            accounts = list(self.covered_accounts)
            if len(set(accounts)) != len(accounts):
                raise SourceEventError("manifest accounts must be unique")
            if any(not isinstance(item, str) or not item for item in accounts):
                raise SourceEventError("manifest accounts must be non-empty strings")
        else:
            if not self.account:
                raise SourceEventError("account is required")
            quantity = _as_int(self.quantity, "quantity")
            if quantity < 0:
                raise SourceEventError("quantity cannot be negative")
            if self.kind == "withdrawal":
                if quantity <= 0:
                    raise SourceEventError("withdrawal quantity must be positive")
                if not self.issued_region:
                    raise SourceEventError("withdrawal issued_region is required")

    def as_dict(self) -> Dict[str, Any]:
        return {
            "source_region": self.source_region,
            "source_position": self.source_position,
            "source_revision": self.source_revision,
            "kind": self.kind,
            "business_day": self.business_day,
            "account": self.account,
            "quantity": self.quantity,
            "covered_accounts": list(self.covered_accounts),
            "issued_region": self.issued_region,
            "ticket_ref": self.ticket_ref,
        }


@dataclass(frozen=True)
class IngestResult:
    event_id: int
    status: str
    reason: str
    adopted: bool


@dataclass(frozen=True)
class RegionPosition:
    region: str
    position: int
    confirmed_position: int
    pending_position: Optional[int]
    revision: int

    def as_dict(self) -> Dict[str, Any]:
        return {
            "region": self.region,
            "position": self.position,
            "confirmed_position": self.confirmed_position,
            "pending_position": self.pending_position,
            "revision": self.revision,
        }


@dataclass(frozen=True)
class AccountState:
    region: str
    account: str
    quantity: int
    adopted_source_region: str
    adopted_source_position: int
    adopted_source_revision: int
    adopted_business_day: int
    withdrawal_source_position: Optional[int] = None
    withdrawal_source_revision: Optional[int] = None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "region": self.region,
            "account": self.account,
            "quantity": self.quantity,
            "source_region": self.adopted_source_region,
            "source_position": self.adopted_source_position,
            "source_revision": self.adopted_source_revision,
            "business_day": self.adopted_business_day,
            "withdrawal_source_position": self.withdrawal_source_position,
            "withdrawal_source_revision": self.withdrawal_source_revision,
        }


@dataclass(frozen=True)
class CloseLine:
    region: str
    account: str
    quantity: int
    source_region: str
    source_position: int
    source_revision: int
    business_day: int
    withdrawal_source_position: Optional[int] = None
    withdrawal_source_revision: Optional[int] = None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "region": self.region,
            "account": self.account,
            "quantity": self.quantity,
            "source_region": self.source_region,
            "source_position": self.source_position,
            "source_revision": self.source_revision,
            "business_day": self.business_day,
            "withdrawal_source_position": self.withdrawal_source_position,
            "withdrawal_source_revision": self.withdrawal_source_revision,
        }


@dataclass(frozen=True)
class CoverageProof:
    manifest_id: int
    source_region: str
    source_position: int
    source_revision: int
    business_day: int
    covered_accounts: Sequence[str]
    observed_accounts: Sequence[str]
    proven_absent: Sequence[str]
    digest: str

    def as_dict(self) -> Dict[str, Any]:
        return {
            "manifest_id": self.manifest_id,
            "source_region": self.source_region,
            "source_position": self.source_position,
            "source_revision": self.source_revision,
            "business_day": self.business_day,
            "covered_accounts": list(self.covered_accounts),
            "observed_accounts": list(self.observed_accounts),
            "proven_absent": list(self.proven_absent),
            "digest": self.digest,
        }


@dataclass(frozen=True)
class WithdrawalDecision:
    event_id: int
    source_region: str
    source_position: int
    account: str
    quantity: int
    issued_region: Optional[str]
    eligible: bool
    applied: bool
    reason: str
    ticket_ref: Optional[str] = None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "event_id": self.event_id,
            "source_region": self.source_region,
            "source_position": self.source_position,
            "account": self.account,
            "quantity": self.quantity,
            "issued_region": self.issued_region,
            "eligible": self.eligible,
            "applied": self.applied,
            "reason": self.reason,
            "ticket_ref": self.ticket_ref,
        }


@dataclass(frozen=True)
class CloseReport:
    seq: int
    published_at: str
    state_digest: str
    source_positions: Sequence[RegionPosition]
    balances: Sequence[AccountState]
    coverage: Sequence[CoverageProof]
    withdrawal_decisions: Sequence[WithdrawalDecision]
    decisions: Sequence[Mapping[str, Any]]
    lines: Sequence[CloseLine]
    totals: Mapping[str, int]
    supersedes: Sequence[int]
    digest: str

    @property
    def overall_total(self) -> int:
        return int(self.totals.get("overall", 0))

    def as_dict(self) -> Dict[str, Any]:
        return {
            "seq": self.seq,
            "published_at": self.published_at,
            "digest": self.digest,
            "state_digest": self.state_digest,
            "totals": dict(self.totals),
            "lines": [line.as_dict() for line in self.lines],
            "balances": [state.as_dict() for state in self.balances],
            "coverage": [proof.as_dict() for proof in self.coverage],
            "withdrawal_decisions": [
                decision.as_dict() for decision in self.withdrawal_decisions
            ],
            "decisions": [dict(item) for item in self.decisions],
            "source_positions": [
                position.as_dict() for position in self.source_positions
            ],
            "supersedes": list(self.supersedes),
        }

    def sealed(self) -> Dict[str, Any]:
        """Return the exact digest-covered payload (without ``digest``)."""
        payload = self.as_dict()
        payload.pop("digest")
        return payload

    @property
    def overall_total(self) -> int:
        return int(self.totals.get("overall", 0))


@dataclass(frozen=True)
class HandoffReceipt:
    ledger_id: str
    generated_at: str
    through_seq: int
    source_positions: Sequence[RegionPosition]
    close_digests: Mapping[int, str]
    balances: Sequence[AccountState]
    coverage: Sequence[CoverageProof]
    withdrawal_decisions: Sequence[WithdrawalDecision]
    decisions: Sequence[Mapping[str, Any]]
    resume: Mapping[str, Mapping[str, Any]]
    order: Sequence[Mapping[str, Any]]

    def as_dict(self) -> Dict[str, Any]:
        return {
            "ledger_id": self.ledger_id,
            "generated_at": self.generated_at,
            "through_seq": self.through_seq,
            "source_positions": [
                position.as_dict() for position in self.source_positions
            ],
            "close_digests": {
                str(seq): value for seq, value in sorted(self.close_digests.items())
            },
            "balances": [state.as_dict() for state in self.balances],
            "coverage": [proof.as_dict() for proof in self.coverage],
            "decisions": [dict(item) for item in self.decisions],
            "withdrawals": [
                decision.as_dict() for decision in self.withdrawal_decisions
            ],
            "resume": {
                region: dict(info) for region, info in sorted(self.resume.items())
            },
            "order": [dict(item) for item in self.order],
        }


class Ledger:
    """A durable settlement ledger backed by one SQLite file."""

    SCHEMA_VERSION = 1

    def __init__(self, path: Any = ":memory:") -> None:
        self.path = str(path) if path is not None else ":memory:"
        self.conn = sqlite3.connect(self.path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        if self.path != ":memory:":
            self.conn.execute("PRAGMA journal_mode = WAL")
            self.conn.execute("PRAGMA synchronous = FULL")
        self._initialize()

    @classmethod
    def open(cls, path: Any) -> "Ledger":
        return cls(path)

    def disconnect(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Ledger":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.disconnect()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    def _initialize(self) -> None:
        self.conn.executescript(
            """
                CREATE TABLE IF NOT EXISTS ledger_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS source_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_region TEXT NOT NULL,
                    source_position INTEGER NOT NULL,
                    source_revision INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    business_day INTEGER NOT NULL,
                    account TEXT,
                    quantity INTEGER,
                    covered_accounts TEXT NOT NULL DEFAULT '[]',
                    observed_accounts TEXT NOT NULL DEFAULT '[]',
                    proven_absent TEXT NOT NULL DEFAULT '[]',
                    decision TEXT NOT NULL DEFAULT '',
                    decision_reason TEXT NOT NULL DEFAULT '',
                    issued_region TEXT,
                    ticket_ref TEXT,
                    event_digest TEXT NOT NULL,
                    received_at TEXT NOT NULL,
                    UNIQUE (source_region, source_position)
                );
                CREATE TABLE IF NOT EXISTS balances (
                    region TEXT NOT NULL,
                    account TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    source_region TEXT NOT NULL,
                    source_position INTEGER NOT NULL,
                    source_revision INTEGER NOT NULL,
                    business_day INTEGER NOT NULL,
                    withdrawal_source_position INTEGER,
                    withdrawal_source_revision INTEGER,
                    PRIMARY KEY (region, account)
                );
                CREATE TABLE IF NOT EXISTS withdrawals (
                    event_id INTEGER PRIMARY KEY,
                    account TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    issued_region TEXT NOT NULL,
                    eligible INTEGER NOT NULL,
                    applied INTEGER NOT NULL,
                    reason TEXT NOT NULL,
                    FOREIGN KEY (event_id) REFERENCES source_events(id)
                );
                CREATE TABLE IF NOT EXISTS source_cursors (
                    region TEXT PRIMARY KEY,
                    confirmed_position INTEGER NOT NULL DEFAULT 0,
                    pending_position INTEGER,
                    last_revision INTEGER NOT NULL DEFAULT 0,
                    max_business_day INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS closes (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    published_at TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    digest TEXT NOT NULL UNIQUE
                );
                """
        )

        with self._write() as conn:
            existing = conn.execute(
                "SELECT value FROM ledger_meta WHERE key = 'schema_version'"
            ).fetchone()
            if existing is None:
                conn.execute(
                    "INSERT INTO ledger_meta(key, value) VALUES('schema_version', ?)",
                    (str(self.SCHEMA_VERSION),),
                )
            if (
                conn.execute(
                    "SELECT 1 FROM ledger_meta WHERE key = 'ledger_id'"
                ).fetchone()
                is None
            ):
                identity = {
                    "schema_version": self.SCHEMA_VERSION,
                    "created_at": utcnow(),
                    "path": self.path,
                }
                conn.execute(
                    "INSERT INTO ledger_meta(key, value) VALUES('ledger_id', ?)",
                    ("L-" + digest(identity)[:24],),
                )

    def _meta(self, key: str) -> str:
        row = self.conn.execute(
            "SELECT value FROM ledger_meta WHERE key = ?", (key,)
        ).fetchone()
        if row is None:
            raise KeyError(key)
        return str(row["value"])

    def _latest_manifest(self, conn: sqlite3.Connection, region: str) -> Any:
        return conn.execute(
            "SELECT * FROM source_events WHERE kind = 'manifest' "
            "AND source_region = ? ORDER BY source_position DESC LIMIT 1",
            (region,),
        ).fetchone()

    def ingest(
        self,
        event: SourceEvent,
        *,
        fail_after_post: bool = False,
    ) -> IngestResult:
        """Accept one source item.

        The event becomes durable in the same transaction that advances the
        *pending* cursor.  Progress is only confirmed by ``publish``; a process
        stop before publication therefore leaves a durable post with an
        unconfirmed cursor, and the next publish produces one new close.
        """
        event.validate()
        event_digest = digest(event.as_dict())
        crash = False

        with self._write() as conn:
            cursor = conn.execute(
                "SELECT * FROM source_cursors WHERE region = ?",
                (event.source_region,),
            ).fetchone()
            if cursor is None:
                confirmed = 0
                pending_position = None
                last_revision = 0
                max_day = 0
                conn.execute(
                    "INSERT INTO source_cursors("
                    "region, confirmed_position, pending_position, "
                    "last_revision, max_business_day, updated_at"
                    ") VALUES (?, 0, NULL, 0, 0, ?)",
                    (event.source_region, utcnow()),
                )
            else:
                confirmed = int(cursor["confirmed_position"])
                pending_position = cursor["pending_position"]
                last_revision = int(cursor["last_revision"])
                max_day = int(cursor["max_business_day"])

            anchor = (
                int(pending_position)
                if pending_position is not None
                else confirmed
            )
            existing = conn.execute(
                "SELECT * FROM source_events WHERE source_region = ? "
                "AND source_position = ?",
                (event.source_region, event.source_position),
            ).fetchone()

            if existing is not None:
                if existing["event_digest"] != event_digest:
                    raise SourceEventError(
                        "source position already holds a different payload"
                    )
                if event.source_position <= confirmed:
                    return IngestResult(
                        event_id=int(existing["id"]),
                        status="duplicate",
                        reason="position already confirmed",
                        adopted=False,
                    )
                return IngestResult(
                    event_id=int(existing["id"]),
                    status="duplicate",
                    reason="position already accepted, awaiting publication",
                    adopted=False,
                )

            if event.source_position != anchor + 1:
                raise SourceEventError(
                    "source gap: expected position "
                    f"{anchor + 1}, got {event.source_position}"
                )

            cur = conn.execute(
                """
                INSERT INTO source_events(
                    source_region, source_position, source_revision, kind,
                    business_day, account, quantity, covered_accounts,
                    observed_accounts, proven_absent, issued_region,
                    ticket_ref, event_digest, received_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '[]', '[]', ?, ?, ?, ?)
                """,
                (
                    event.source_region,
                    event.source_position,
                    event.source_revision,
                    event.kind,
                    event.business_day,
                    event.account,
                    event.quantity,
                    canonical(list(event.covered_accounts)),
                    event.issued_region,
                    event.ticket_ref,
                    event_digest,
                    utcnow(),
                ),
            )
            event_id = int(cur.lastrowid)
            status, reason, adopted = self._apply_event(conn, event, event_id)

            conn.execute(
                "UPDATE source_events SET decision = ?, decision_reason = ? "
                "WHERE id = ?",
                (status, reason, event_id),
            )
            conn.execute(
                """
                UPDATE source_cursors SET pending_position = ?,
                    last_revision = MAX(last_revision, ?),
                    max_business_day = MAX(max_business_day, ?),
                    updated_at = ?
                WHERE region = ?
                """,
                (
                    event.source_position,
                    event.source_revision,
                    event.business_day,
                    utcnow(),
                    event.source_region,
                ),
            )
            crash = fail_after_post

        if crash:
            raise SimulatedCrash(
                "simulated stop after durable post and before progress confirmation"
            )
        return IngestResult(
            event_id=event_id,
            status=status,
            reason=reason,
            adopted=adopted,
        )

    def _apply_event(
        self,
        conn: sqlite3.Connection,
        event: SourceEvent,
        event_id: int,
    ) -> tuple[str, str, bool]:
        if event.kind == "balance":
            return self._apply_balance(conn, event)
        if event.kind == "manifest":
            return self._apply_manifest(conn, event)
        return self._apply_withdrawal(conn, event, event_id)

    def _apply_balance(
        self,
        conn: sqlite3.Connection,
        event: SourceEvent,
    ) -> tuple[str, str, bool]:
        assert event.account is not None and event.quantity is not None

        manifest = self._latest_manifest(conn, event.source_region)
        if manifest is not None and event.source_revision < int(
            manifest["source_revision"]
        ):
            covered = set(json_loads(manifest["covered_accounts"], []))
            if event.account not in covered:
                return (
                    "ignored",
                    "complete manifest proves account absent in this region",
                    False,
                )

        balance = conn.execute(
            "SELECT * FROM balances WHERE region = ? AND account = ?",
            (event.source_region, event.account),
        ).fetchone()

        if balance is None:
            conn.execute(
                """
                INSERT INTO balances(
                    region, account, quantity, source_region,
                    source_position, source_revision, business_day
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.source_region,
                    event.account,
                    event.quantity,
                    event.source_region,
                    event.source_position,
                    event.source_revision,
                    event.business_day,
                ),
            )
            return "accepted", "initial balance adopted", True

        if event.source_revision > int(balance["source_revision"]):
            conn.execute(
                """
                UPDATE balances SET quantity = ?, source_region = ?,
                    source_position = ?, source_revision = ?, business_day = ?
                WHERE region = ? AND account = ?
                """,
                (
                    event.quantity,
                    event.source_region,
                    event.source_position,
                    event.source_revision,
                    event.business_day,
                    event.source_region,
                    event.account,
                ),
            )
            return "accepted", "newer source revision adopted", True

        if event.source_revision == int(balance["source_revision"]):
            if event.quantity == int(balance["quantity"]):
                return "ignored", "same source revision and quantity", False
            raise SourceEventError(
                "same source revision carries a different quantity"
            )

        return "ignored", "older source revision cannot resurrect a balance", False

    def _apply_manifest(
        self,
        conn: sqlite3.Connection,
        event: SourceEvent,
    ) -> tuple[str, str, bool]:
        observed = [
            str(row["account"])
            for row in conn.execute(
                "SELECT account FROM balances WHERE region = ? ORDER BY account",
                (event.source_region,),
            )
        ]
        covered = sorted(set(event.covered_accounts))
        absent = sorted(set(observed) - set(covered))
        conn.execute(
            "UPDATE source_events SET observed_accounts = ?, proven_absent = ? "
            "WHERE id = (SELECT id FROM source_events WHERE source_region = ? "
            "AND source_position = ?)",
            (
                canonical(observed),
                canonical(absent),
                event.source_region,
                event.source_position,
            ),
        )
        for account in absent:
            conn.execute(
                "DELETE FROM balances WHERE region = ? AND account = ? "
                "AND source_revision <= ?",
                (event.source_region, account, event.source_revision),
            )
        return (
            "accepted",
            "complete manifest recorded"
            + (f"; retracted {', '.join(absent)}" if absent else ""),
            bool(absent),
        )

    def _apply_withdrawal(
        self,
        conn: sqlite3.Connection,
        event: SourceEvent,
        event_id: int,
    ) -> tuple[str, str, bool]:
        assert event.account is not None and event.quantity is not None
        assert event.issued_region is not None

        owners = [
            str(row["region"])
            for row in conn.execute(
                "SELECT region FROM balances WHERE account = ? ORDER BY region",
                (event.account,),
            )
        ]
        eligible = False
        applied = False
        status = "rejected"
        reason = ""

        if not owners:
            reason = "no balance exists for account"
        elif len(set(owners)) > 1:
            reason = "account exists in more than one owning region"
        else:
            owner = owners[0]
            balance = conn.execute(
                "SELECT * FROM balances WHERE region = ? AND account = ?",
                (owner, event.account),
            ).fetchone()
            assert balance is not None
            if event.issued_region != owner:
                reason = "issuer is not the owning region"
            elif event.source_region != owner:
                reason = "source stream does not own the account"
            elif event.source_revision < int(balance["source_revision"]):
                reason = "stale withdrawal revision"
            else:
                eligible = True
                if event.quantity > int(balance["quantity"]):
                    reason = "withdrawal exceeds current balance"
                else:
                    conn.execute(
                        """
                        UPDATE balances SET quantity = quantity - ?,
                            withdrawal_source_position = ?,
                            withdrawal_source_revision = ?
                        WHERE region = ? AND account = ?
                        """,
                        (
                            event.quantity,
                            event.source_position,
                            event.source_revision,
                            owner,
                            event.account,
                        ),
                    )
                    applied = True
                    status = "accepted"
                    reason = "authorized withdrawal applied"

        conn.execute(
            """
            INSERT INTO withdrawals(
                event_id, account, quantity, issued_region,
                eligible, applied, reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                event.account,
                event.quantity,
                event.issued_region,
                int(eligible),
                int(applied),
                reason,
            ),
        )
        return status, reason, applied

    def _state(self, conn: sqlite3.Connection) -> Dict[str, Any]:
        cursors = list(
            conn.execute("SELECT * FROM source_cursors ORDER BY region")
        )

        targets = []
        for row in cursors:
            pending = row["pending_position"]
            target = int(pending) if pending is not None else int(
                row["confirmed_position"]
            )
            targets.append(
                {
                    "region": row["region"],
                    "position": target,
                    "revision": int(row["last_revision"]),
                }
            )

        balances = [
            {
                "region": row["region"],
                "account": row["account"],
                "quantity": int(row["quantity"]),
                "source_region": row["source_region"],
                "source_position": int(row["source_position"]),
                "source_revision": int(row["source_revision"]),
                "business_day": int(row["business_day"]),
                "withdrawal_source_position": row[
                    "withdrawal_source_position"
                ],
                "withdrawal_source_revision": row[
                    "withdrawal_source_revision"
                ],
            }
            for row in conn.execute(
                "SELECT * FROM balances ORDER BY region, account"
            )
        ]

        coverage = []
        for row in conn.execute(
            "SELECT * FROM source_events WHERE kind = 'manifest' ORDER BY id"
        ):
            covered = sorted(json_loads(row["covered_accounts"], []))
            observed = sorted(json_loads(row["observed_accounts"], []))
            absent = sorted(json_loads(row["proven_absent"], []))
            proof = {
                "manifest_id": int(row["id"]),
                "source_region": row["source_region"],
                "source_position": int(row["source_position"]),
                "source_revision": int(row["source_revision"]),
                "business_day": int(row["business_day"]),
                "covered_accounts": covered,
                "observed_accounts": observed,
                "proven_absent": absent,
            }
            proof["digest"] = digest(proof)
            coverage.append(proof)

        withdrawals = []
        for row in conn.execute(
            "SELECT e.*, w.eligible AS w_eligible, w.applied AS w_applied, "
            "w.reason AS w_reason FROM source_events e "
            "JOIN withdrawals w ON w.event_id = e.id "
            "WHERE e.kind = 'withdrawal' ORDER BY e.id"
        ):
            withdrawals.append(
                {
                    "event_id": int(row["id"]),
                    "source_region": row["source_region"],
                    "source_position": int(row["source_position"]),
                    "account": row["account"],
                    "quantity": int(row["quantity"]),
                    "issued_region": row["issued_region"],
                    "eligible": bool(row["w_eligible"]),
                    "applied": bool(row["w_applied"]),
                    "reason": row["w_reason"],
                    "ticket_ref": row["ticket_ref"],
                }
            )

        totals = {str(row["region"]): 0 for row in cursors}
        for item in balances:
            totals[item["region"]] = totals.get(item["region"], 0) + item[
                "quantity"
            ]
        totals["overall"] = sum(
            value for key, value in totals.items() if key != "overall"
        )

        decisions = [
            {
                "event_id": int(row["id"]),
                "source_region": row["source_region"],
                "source_position": int(row["source_position"]),
                "source_revision": int(row["source_revision"]),
                "kind": row["kind"],
                "business_day": int(row["business_day"]),
                "account": row["account"],
                "quantity": row["quantity"],
                "decision": row["decision"],
                "reason": row["decision_reason"],
            }
            for row in conn.execute(
                "SELECT * FROM source_events ORDER BY id"
            )
        ]

        state = {
            "targets": targets,
            "balances": balances,
            "coverage": coverage,
            "withdrawals": withdrawals,
            "decisions": decisions,
            "totals": totals,
        }
        state["state_digest"] = digest(state)
        return state

    def publish(self) -> CloseReport:
        """Publish one new close for the current durable state.

        Publishing is idempotent: if the semantic state has not advanced since
        the latest close, the latest close is returned instead of creating a
        duplicate.  A durable but unconfirmed post changes the target cursor,
        so recovery publishes exactly one new close.
        """
        with self._write() as conn:
            latest_row = conn.execute(
                "SELECT * FROM closes ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            state = self._state(conn)
            pending = conn.execute(
                "SELECT COUNT(*) AS n FROM source_cursors "
                "WHERE pending_position IS NOT NULL"
            ).fetchone()
            has_pending = bool(pending["n"])
            if latest_row is not None and not has_pending:
                latest_payload = json_loads(latest_row["payload"], {})
                if latest_payload.get("state_digest") == state["state_digest"]:
                    return self.close(int(latest_row["seq"]))

            previous_seq = (
                int(latest_row["seq"]) if latest_row is not None else 0
            )
            seq = previous_seq + 1
            payload: Dict[str, Any] = {
                "seq": seq,
                "published_at": utcnow(),
                "state_digest": state["state_digest"],
                "totals": state["totals"],
                "source_positions": [],
                "balances": state["balances"],
                "coverage": state["coverage"],
                "withdrawal_decisions": state["withdrawals"],
                "decisions": state["decisions"],
                "lines": [
                    {
                        "region": item["region"],
                        "account": item["account"],
                        "quantity": item["quantity"],
                        "source_region": item["source_region"],
                        "source_position": item["source_position"],
                        "source_revision": item["source_revision"],
                        "business_day": item["business_day"],
                        "withdrawal_source_position": item[
                            "withdrawal_source_position"
                        ],
                        "withdrawal_source_revision": item[
                            "withdrawal_source_revision"
                        ],
                    }
                    for item in state["balances"]
                ],
                "supersedes": [previous_seq] if previous_seq else [],
            }
            for cursor in conn.execute(
                "SELECT * FROM source_cursors ORDER BY region"
            ):
                pending = cursor["pending_position"]
                target = int(pending) if pending is not None else int(
                    cursor["confirmed_position"]
                )
                payload["source_positions"].append(
                    {
                        "region": cursor["region"],
                        "position": target,
                        "confirmed_position": target,
                        "pending_position": None,
                        "revision": int(cursor["last_revision"]),
                    }
                )
            payload["digest"] = digest(payload)
            conn.execute(
                "INSERT INTO closes(seq, published_at, payload, digest) "
                "VALUES (?, ?, ?, ?)",
                (
                    seq,
                    payload["published_at"],
                    canonical(payload),
                    payload["digest"],
                ),
            )
            conn.execute(
                "UPDATE source_cursors SET confirmed_position = pending_position, "
                "pending_position = NULL, updated_at = ? "
                "WHERE pending_position IS NOT NULL",
                (utcnow(),),
            )

        return self.close(seq)

    def close(self, seq: int) -> CloseReport:
        row = self.conn.execute(
            "SELECT * FROM closes WHERE seq = ?", (seq,)
        ).fetchone()
        if row is None:
            raise KeyError(f"no close {seq}")
        return self._report(json_loads(row["payload"], {}))

    def _report(self, payload: Mapping[str, Any]) -> CloseReport:
        return CloseReport(
            seq=int(payload["seq"]),
            published_at=str(payload["published_at"]),
            state_digest=str(payload["state_digest"]),
            source_positions=[
                RegionPosition(
                    region=item["region"],
                    position=int(item["position"]),
                    confirmed_position=int(item["confirmed_position"]),
                    pending_position=(
                        int(item["pending_position"])
                        if item["pending_position"] is not None
                        else None
                    ),
                    revision=int(item["revision"]),
                )
                for item in payload["source_positions"]
            ],
            balances=[
                AccountState(
                    region=item["region"],
                    account=item["account"],
                    quantity=int(item["quantity"]),
                    adopted_source_region=item["source_region"],
                    adopted_source_position=int(item["source_position"]),
                    adopted_source_revision=int(item["source_revision"]),
                    adopted_business_day=int(item["business_day"]),
                    withdrawal_source_position=item.get(
                        "withdrawal_source_position"
                    ),
                    withdrawal_source_revision=item.get(
                        "withdrawal_source_revision"
                    ),
                )
                for item in payload["balances"]
            ],
            coverage=[
                CoverageProof(
                    manifest_id=int(item["manifest_id"]),
                    source_region=item["source_region"],
                    source_position=int(item["source_position"]),
                    source_revision=int(item["source_revision"]),
                    business_day=int(item["business_day"]),
                    covered_accounts=tuple(item["covered_accounts"]),
                    observed_accounts=tuple(item["observed_accounts"]),
                    proven_absent=tuple(item["proven_absent"]),
                    digest=item["digest"],
                )
                for item in payload["coverage"]
            ],
            withdrawal_decisions=[
                WithdrawalDecision(
                    event_id=int(item["event_id"]),
                    source_region=item["source_region"],
                    source_position=int(item["source_position"]),
                    account=item["account"],
                    quantity=int(item["quantity"]),
                    issued_region=item["issued_region"],
                    eligible=bool(item["eligible"]),
                    applied=bool(item["applied"]),
                    reason=item["reason"],
                    ticket_ref=item.get("ticket_ref"),
                )
                for item in payload["withdrawal_decisions"]
            ],
            decisions=[dict(item) for item in payload["decisions"]],
            lines=[
                CloseLine(
                    region=item["region"],
                    account=item["account"],
                    quantity=int(item["quantity"]),
                    source_region=item["source_region"],
                    source_position=int(item["source_position"]),
                    source_revision=int(item["source_revision"]),
                    business_day=int(item["business_day"]),
                    withdrawal_source_position=item.get(
                        "withdrawal_source_position"
                    ),
                    withdrawal_source_revision=item.get(
                        "withdrawal_source_revision"
                    ),
                )
                for item in payload["lines"]
            ],
            totals=dict(payload["totals"]),
            supersedes=tuple(payload["supersedes"]),
            digest=str(payload["digest"]),
        )

    def latest(self) -> CloseReport:
        row = self.conn.execute("SELECT MAX(seq) AS seq FROM closes").fetchone()
        if row is None or row["seq"] is None:
            raise KeyError("no close published")
        return self.close(int(row["seq"]))

    def closes(self) -> List[CloseReport]:
        return [
            self.close(int(row["seq"]))
            for row in self.conn.execute("SELECT seq FROM closes ORDER BY seq")
        ]

    def receipt(self, seq: Optional[int] = None) -> HandoffReceipt:
        report = self.latest() if seq is None else self.close(seq)
        positions = {
            item.region: item for item in report.source_positions
        }
        resume: Dict[str, Dict[str, Any]] = {}
        ordered: List[Dict[str, Any]] = []
        for row in self.conn.execute(
            "SELECT * FROM source_cursors ORDER BY region"
        ):
            region = str(row["region"])
            position = positions.get(region)
            if position is None:
                raise KeyError(f"close {report.seq} has no position for {region}")
            after = position.position
            next_position = after + 1
            adopted = [
                {
                    "account": state.account,
                    "source_region": state.adopted_source_region,
                    "source_position": state.adopted_source_position,
                    "source_revision": state.adopted_source_revision,
                    "business_day": state.adopted_business_day,
                    "quantity": state.quantity,
                    "withdrawal_source_position": (
                        state.withdrawal_source_position
                    ),
                    "withdrawal_source_revision": (
                        state.withdrawal_source_revision
                    ),
                }
                for state in report.balances
                if state.region == region
            ]
            proofs = [
                {
                    "source_region": proof.source_region,
                    "source_position": proof.source_position,
                    "source_revision": proof.source_revision,
                    "business_day": proof.business_day,
                    "covered_accounts": list(proof.covered_accounts),
                    "proven_absent": list(proof.proven_absent),
                    "digest": proof.digest,
                }
                for proof in report.coverage
                if proof.source_region == region
            ]
            info = {
                "after_source_position": after,
                "next_source_position": next_position,
                "max_business_day_seen": int(row["max_business_day"]),
                "adopted": adopted,
                "adopted_source_revision": max(
                    (item["source_revision"] for item in adopted), default=0
                ),
                "coverage_proofs": proofs,
            }
            resume[region] = info
            ordered.append(
                {
                    "region": region,
                    "after_source_position": after,
                    "next_source_position": next_position,
                    "position_digest": digest(
                        {
                            "region": region,
                            "after_source_position": after,
                            "next_source_position": next_position,
                        }
                    ),
                }
            )

        return HandoffReceipt(
            ledger_id=self._meta("ledger_id"),
            generated_at=utcnow(),
            through_seq=report.seq,
            source_positions=report.source_positions,
            close_digests={item.seq: item.digest for item in self.closes()},
            balances=report.balances,
            coverage=report.coverage,
            withdrawal_decisions=report.withdrawal_decisions,
            decisions=report.decisions,
            resume=resume,
            order=ordered,
        )

    def verify(self) -> List[Dict[str, Any]]:
        checks: List[Dict[str, Any]] = []
        closes = self.closes()
        expected = list(range(1, len(closes) + 1))
        actual = [item.seq for item in closes]
        checks.append(
            {
                "name": "contiguous_close_sequence",
                "ok": actual == expected,
                "detail": {"expected": expected, "actual": actual},
            }
        )

        for report in closes:
            payload = json_loads(
                self.conn.execute(
                    "SELECT payload FROM closes WHERE seq = ?", (report.seq,)
                ).fetchone()["payload"],
                {},
            )
            claimed = payload.pop("digest")
            checks.append(
                {
                    "name": f"close_{report.seq}_digest",
                    "ok": claimed == digest(payload),
                    "detail": {"claimed": claimed, "computed": digest(payload)},
                }
            )
            line_total = sum(line.quantity for line in report.lines)
            region_total = sum(
                value
                for key, value in report.totals.items()
                if key != "overall"
            )
            checks.append(
                {
                    "name": f"close_{report.seq}_totals",
                    "ok": line_total == region_total == report.overall_total,
                    "detail": {
                        "line_total": line_total,
                        "region_total": region_total,
                        "overall": report.overall_total,
                    },
                }
            )
            for proof in report.coverage:
                checks.append(
                    {
                        "name": (
                            f"close_{report.seq}_coverage_"
                            f"{proof.source_region}_{proof.source_position}"
                        ),
                        "ok": list(proof.proven_absent)
                        == sorted(
                            set(proof.observed_accounts)
                            - set(proof.covered_accounts)
                        ),
                        "detail": proof.as_dict(),
                    }
                )
            for decision in report.withdrawal_decisions:
                owner_ok = (
                    decision.issued_region == decision.source_region
                )
                checks.append(
                    {
                        "name": (
                            f"close_{report.seq}_withdrawal_"
                            f"{decision.event_id}"
                        ),
                        "ok": (
                            decision.applied
                            and decision.eligible
                            and owner_ok
                        )
                        or (not decision.applied and not decision.eligible)
                        or (
                            decision.eligible
                            and not decision.applied
                            and decision.reason
                            == "withdrawal exceeds current balance"
                        ),
                        "detail": decision.as_dict(),
                    }
                )

        receipt = self.receipt()
        for region, info in receipt.resume.items():
            checks.append(
                {
                    "name": f"resume_{region}",
                    "ok": info["next_source_position"]
                    == info["after_source_position"] + 1,
                    "detail": dict(info),
                }
            )
        return checks
