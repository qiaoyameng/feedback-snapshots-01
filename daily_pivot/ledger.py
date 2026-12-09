"""Confirmed-version resolution for accounting entries."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from .model import Transaction


@dataclass(frozen=True)
class IngestDecision:
    store_id: str
    entry_id: str
    revision: int
    accepted: bool
    reason: str
    kept_revision: int | None

    def to_json(self) -> dict:
        return {
            "store_id": self.store_id,
            "entry_id": self.entry_id,
            "revision": self.revision,
            "accepted": self.accepted,
            "reason": self.reason,
            "kept_revision": self.kept_revision,
        }


class Ledger:
    """Keep the latest confirmed version of each store entry.

    A late-arriving copy of an older revision is recorded but never replaces
    the confirmed newer version.  This is the safeguard required by the
    sample: a late copy of old order 1 must not restore North transport to 40.

    Entry numbers are scoped by store: ``(store_id, entry_id)`` is the
    identity, so two stores can legitimately both have an entry ``"1"``.
    """

    def __init__(self, transactions: Iterable[Transaction] = ()) -> None:
        self._active: dict[tuple[str, str], Transaction] = {}
        self.decisions: list[IngestDecision] = []
        for transaction in transactions:
            self.ingest(transaction)

    @staticmethod
    def key(transaction: Transaction) -> tuple[str, str]:
        return (transaction.store_id, transaction.entry_id)

    def ingest(self, transaction: Transaction) -> IngestDecision:
        decision = self._ingest(transaction)
        self.decisions.append(decision)
        return decision

    def _ingest(self, transaction: Transaction) -> IngestDecision:
        identity = self.key(transaction)
        current = self._active.get(identity)
        if current is None:
            self._active[identity] = transaction
            return IngestDecision(
                transaction.store_id,
                transaction.entry_id,
                transaction.revision,
                True,
                "first_confirmed_version",
                transaction.revision,
            )

        if transaction.revision > current.revision:
            self._active[identity] = transaction
            return IngestDecision(
                transaction.store_id,
                transaction.entry_id,
                transaction.revision,
                True,
                "newer_confirmed_version",
                transaction.revision,
            )

        if (
            transaction.revision == current.revision
            and transaction.confirmed_at > current.confirmed_at
        ):
            self._active[identity] = transaction
            return IngestDecision(
                transaction.store_id,
                transaction.entry_id,
                transaction.revision,
                True,
                "later_confirmation_same_revision",
                transaction.revision,
            )

        return IngestDecision(
            transaction.store_id,
            transaction.entry_id,
            transaction.revision,
            False,
            "older_or_duplicate_version_ignored",
            current.revision,
        )

    def ingest_many(self, transactions: Iterable[Transaction]) -> list[IngestDecision]:
        return [self.ingest(transaction) for transaction in transactions]

    def active(self) -> tuple[Transaction, ...]:
        return tuple(
            sorted(
                self._active.values(),
                key=lambda t: (t.store_id, t.entry_id, t.revision),
            )
        )

    def active_by_entry(self) -> dict[str, Transaction]:
        """Entry-id keyed view; only unambiguous when ids are unique."""
        return {
            transaction.entry_id: transaction
            for transaction in self._active.values()
        }

    def get(self, entry_id: str, store_id: str = "") -> Transaction | None:
        return self._active.get((store_id, entry_id))
