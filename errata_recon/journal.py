"""Append-only issuance journal with idempotent acceptance semantics.

The journal is deliberately small and file-backed so an operator can inspect
it without a database.  Every event is a JSON object on its own line.

Key behaviours:

* ``accept`` records one acceptance per approval/ticket pair, even when the
  approval covers a paired debit and credit; a distinct approval or ticket
  with the same amount is still retained.
* ``issue`` only succeeds when an accepted approval exists; issuing produces
  a product version.
* ``reopen`` is allowed only for a ticket whose product was genuinely issued.
* ``reissue`` reuses the product for the same approval and writes no second
  acceptance record.
"""

from __future__ import annotations

import dataclasses
import datetime as _dt
import json
import os
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .model import (
    Approval,
    ErrataEntry,
    ReconError,
    money,
    money_text,
    text_value,
    utc_now,
)


def _today() -> str:
    return _dt.date.today().isoformat()


@dataclasses.dataclass
class Acceptance:
    approval_key: str
    ticket_id: str
    side: str
    document: str
    amount: Optional[Any]
    accepted_at: str
    entry_id: str = ""
    approval_id: str = ""
    history_key: str = ""
    status: str = "accepted"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "approval_key": self.approval_key,
            "approval_id": self.approval_id or self.approval_key,
            "ticket_id": self.ticket_id,
            "side": self.side,
            "document": self.document,
            "amount": money_text(self.amount),
            "accepted_at": self.accepted_at,
            "entry_id": self.entry_id,
            "history_key": self.history_key,
            "status": self.status,
        }


@dataclasses.dataclass
class Product:
    version: int
    ticket_id: str
    approval_key: str
    issued_at: str
    amount: Optional[Any] = None
    state: str = "issued"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "ticket_id": self.ticket_id,
            "approval_key": self.approval_key,
            "issued_at": self.issued_at,
            "amount": money_text(self.amount),
            "state": self.state,
        }


class Journal:
    """A line-oriented JSON journal."""

    def __init__(self, path: Optional[str] = None) -> None:
        self.path = path
        self.events: List[Dict[str, Any]] = []
        self.acceptances: List[Acceptance] = []
        self.products: List[Product] = []
        if path:
            self.load()

    # ------------------------------------------------------------------
    def load(self) -> None:
        if not self.path or not os.path.exists(self.path):
            return
        self.events = []
        self.acceptances = []
        self.products = []
        with open(self.path, "r", encoding="utf-8-sig") as handle:
            for line_number, line in enumerate(handle, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ReconError("%s:%d: invalid journal event: %s" % (self.path, line_number, exc)) from exc
                self._apply(event)

    def _apply(self, event: Dict[str, Any]) -> None:
        self.events.append(event)
        kind = event.get("event")
        if kind == "accepted":
            self.acceptances.append(
                Acceptance(
                    approval_key=text_value(event.get("approval_key")),
                    ticket_id=text_value(event.get("ticket_id")),
                    side=text_value(event.get("side")),
                    document=text_value(event.get("document")),
                    amount=money(event.get("amount")) if event.get("amount") is not None else None,
                    accepted_at=text_value(event.get("accepted_at")),
                    entry_id=text_value(event.get("entry_id")),
                    approval_id=text_value(event.get("approval_id")),
                    history_key=text_value(event.get("history_key")),
                )
            )
        elif kind == "issued":
            self.products.append(
                Product(
                    version=int(event.get("version") or 0),
                    ticket_id=text_value(event.get("ticket_id")),
                    approval_key=text_value(event.get("approval_key")),
                    issued_at=text_value(event.get("issued_at")),
                    amount=money(event.get("amount")) if event.get("amount") is not None else None,
                    state=text_value(event.get("state")) or "issued",
                )
            )

    def _append(self, event: Dict[str, Any]) -> None:
        self._apply(event)
        if not self.path:
            return
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, sort_keys=True, ensure_ascii=False) + "\n")

    # ------------------------------------------------------------------
    @staticmethod
    def identity(
        approval_key: str,
        ticket_id: str,
        document: str,
    ) -> Tuple[str, str, str]:
        """Identity of one acceptance.

        The unit is ``approval + ticket + original document``.  Side is not
        part of the identity because one approval may cover a paired debit
        and credit; a same-amount adjustment against another original document
        stays separate.  Re-sending the same approval for the same document
        remains one acceptance.
        """
        return (
            approval_key.strip().lower(),
            ticket_id.strip().lower(),
            document.strip().lower(),
        )

    def accept(
        self,
        approval: Approval,
        *,
        entry: Optional[ErrataEntry] = None,
        history_key: str = "",
    ) -> bool:
        """Record one acceptance.  Returns ``False`` when already accepted."""
        approval_key = approval.approval_key or approval.approval_id
        if not approval_key:
            raise ReconError("approval has no approval id or key")
        ticket_id = approval.ticket_id or approval.pair_id or (entry.ticket_id if entry else "")
        document = approval.document or (entry.document if entry else "") or ""
        identity = self.identity(approval_key, ticket_id, document)
        for existing in self.acceptances:
            if self.identity(
                existing.approval_key, existing.ticket_id, existing.document
            ) == identity:
                return False
        event = {
            "event": "accepted",
            "approval_key": approval_key,
            "approval_id": approval.approval_id,
            "ticket_id": ticket_id,
            "side": approval.side or (entry.side if entry else "") or "",
            "document": document,
            "amount": money_text(
                approval.amount
                if approval.amount is not None
                else (entry.old if entry else None)
            ),
            "entry_id": entry.errata_id if entry else "",
            "accepted_at": approval.processed_at or utc_now(),
            "history_key": history_key,
        }
        self._append(event)
        return True

    def accept_entry(self, entry: ErrataEntry) -> bool:
        return self.accept(
            Approval(
                approval_id=entry.approval_id or entry.ticket_id or entry.errata_id,
                approval_key=entry.approval_id or entry.ticket_id or entry.errata_id,
                ticket_id=entry.ticket_id,
                pair_id=entry.pair_id,
                side=entry.side,
                amount=entry.old,
                document=entry.document,
            ),
            entry=entry,
        )

    def _product_for(self, approval_key: str, ticket_id: str) -> Optional[Product]:
        for product in reversed(self.products):
            if product.ticket_id.lower() == ticket_id.lower() and product.approval_key.lower() == approval_key.lower():
                return product
        return None

    def issue(
        self,
        ticket_id: str,
        approval_key: str,
        *,
        amount: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Issue a product once; a repeat is an idempotent no-op."""
        existing = self._product_for(approval_key, ticket_id)
        if existing is not None and existing.state == "issued":
            return {
                "status": "already_issued",
                "product": existing.to_dict(),
                "ticket_id": ticket_id,
                "approval_key": approval_key,
            }
        if not self._acceptance_for(approval_key, ticket_id):
            return {
                "status": "rejected_unaccepted",
                "reason": "no accepted approval for ticket %r" % (ticket_id,),
                "ticket_id": ticket_id,
                "approval_key": approval_key,
            }
        version = 1 + max(
            [product.version for product in self.products if product.ticket_id.lower() == ticket_id.lower()]
            or [0]
        )
        event = {
            "event": "issued",
            "version": version,
            "ticket_id": ticket_id,
            "approval_key": approval_key,
            "amount": money_text(money(amount) if amount is not None else None),
            "issued_at": utc_now(),
            "state": "issued",
        }
        self._append(event)
        product = self._product_for(approval_key, ticket_id)
        return {
            "status": "issued",
            "product": None if product is None else product.to_dict(),
            "ticket_id": ticket_id,
            "approval_key": approval_key,
        }

    def _acceptance_for(self, approval_key: str, ticket_id: str) -> Optional[Acceptance]:
        for acceptance in self.acceptances:
            if acceptance.approval_key.lower() == approval_key.lower() and acceptance.ticket_id.lower() == ticket_id.lower():
                return acceptance
        return None

    def reopen(self, ticket_id: str, approval_key: str) -> Dict[str, Any]:
        product = self._product_for(approval_key, ticket_id)
        if product is None or product.state != "issued":
            return {
                "status": "rejected_not_issued",
                "reason": "ticket %r has no successfully issued product" % (ticket_id,),
                "ticket_id": ticket_id,
                "approval_key": approval_key,
            }
        event = {
            "event": "reopened",
            "ticket_id": ticket_id,
            "approval_key": approval_key,
            "from_version": product.version,
            "reopened_at": utc_now(),
        }
        self._append(event)
        return {
            "status": "reopened",
            "ticket_id": ticket_id,
            "approval_key": approval_key,
            "from_version": product.version,
        }

    def reissue(self, ticket_id: str, approval_key: str) -> Dict[str, Any]:
        """Re-send the same approval; the acceptance remains a single record."""
        product = self._product_for(approval_key, ticket_id)
        acceptance = self._acceptance_for(approval_key, ticket_id)
        if product is None:
            return {
                "status": "rejected_not_issued",
                "reason": "ticket %r has no issued product to reissue" % (ticket_id,),
                "ticket_id": ticket_id,
                "approval_key": approval_key,
            }
        event = {
            "event": "reissued",
            "ticket_id": ticket_id,
            "approval_key": approval_key,
            "version": product.version,
            "acceptance_count": len(
                [
                    a
                    for a in self.acceptances
                    if a.approval_key.lower() == approval_key.lower()
                    and a.ticket_id.lower() == ticket_id.lower()
                ]
            ),
            "reissued_at": utc_now(),
        }
        self._append(event)
        return {
            "status": "reissued",
            "ticket_id": ticket_id,
            "approval_key": approval_key,
            "version": product.version,
            "acceptance_count": event["acceptance_count"],
            "acceptance": None if acceptance is None else acceptance.to_dict(),
        }

    def supersede(self, ticket_id: str, approval_key: str) -> Dict[str, Any]:
        """Invalidate the current product so a reopen can produce a new one."""
        product = self._product_for(approval_key, ticket_id)
        if product is None:
            return {
                "status": "rejected_not_issued",
                "reason": "ticket %r has no product to supersede" % (ticket_id,),
                "ticket_id": ticket_id,
                "approval_key": approval_key,
            }
        event = {
            "event": "superseded",
            "ticket_id": ticket_id,
            "approval_key": approval_key,
            "version": product.version,
            "superseded_at": utc_now(),
        }
        self._append(event)
        # Mark the in-memory product so a subsequent issue creates version+1.
        product.state = "superseded"
        return {
            "status": "superseded",
            "ticket_id": ticket_id,
            "approval_key": approval_key,
            "version": product.version,
        }

    def reopen_and_reissue(
        self, ticket_id: str, approval_key: str, *, amount: Optional[Any] = None
    ) -> Dict[str, Any]:
        """Reopen a genuinely issued ticket and issue its next version."""
        reopened = self.reopen(ticket_id, approval_key)
        if reopened["status"] != "reopened":
            return reopened
        self.supersede(ticket_id, approval_key)
        result = self.issue(ticket_id, approval_key, amount=amount)
        if result["status"] != "issued":
            return result
        return {
            "status": "reissued_new_version",
            "ticket_id": ticket_id,
            "approval_key": approval_key,
            "version": result["product"]["version"],
            "product": result["product"],
            "acceptances": len(
                [
                    acceptance
                    for acceptance in self.acceptances
                    if acceptance.approval_key.lower() == approval_key.lower()
                    and acceptance.ticket_id.lower() == ticket_id.lower()
                ]
            ),
        }

    # ------------------------------------------------------------------
    def acceptances_for_entry(self, entry: ErrataEntry) -> List[Approval]:
        found: List[Approval] = []
        keys = {
            entry.approval_id.strip().lower(),
            entry.ticket_id.strip().lower(),
            entry.pair_id.strip().lower(),
        }
        for acceptance in self.acceptances:
            if acceptance.approval_key.strip().lower() in keys or acceptance.ticket_id.strip().lower() in keys:
                found.append(
                    Approval(
                        approval_id=acceptance.approval_id or acceptance.approval_key,
                        approval_key=acceptance.approval_key,
                        ticket_id=acceptance.ticket_id,
                        side=acceptance.side,
                        amount=acceptance.amount,
                        document=acceptance.document,
                        status="processed",
                        processed_at=acceptance.accepted_at,
                    )
                )
        return found

    def evidence_for_amount(self, amount: Any) -> List[Dict[str, Any]]:
        target = money(amount)
        evidence = []
        for product in self.products:
            if product.amount == target:
                acceptance = None
                for candidate in self.acceptances:
                    if (
                        candidate.approval_key.lower() == product.approval_key.lower()
                        and candidate.ticket_id.lower() == product.ticket_id.lower()
                    ):
                        acceptance = candidate.to_dict()
                        break
                evidence.append(
                    {
                        "ticket_id": product.ticket_id,
                        "approval_key": product.approval_key,
                        "version": product.version,
                        "issued_at": product.issued_at,
                        "amount": money_text(product.amount),
                        "acceptance": acceptance,
                    }
                )
        return evidence
