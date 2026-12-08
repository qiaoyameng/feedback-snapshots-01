"""Signed external issuance receipts and hash-chained receipt journals.

The issuance authority is the external trust anchor for the intake system.
Every receipt is a JSON object with an HMAC-SHA256 signature over its
canonical (sorted-key, compact) encoding.  The intake only accepts receipts
whose signature verifies against the out-of-band verification key.

Each channel keeps its own append-only ``ReceiptJournal`` (JSONL) with a
hash chain over the receipts it observed.  A journal can be reopened from
disk in a fresh process; replay verifies sequence numbers, the chain links
and every embedded receipt signature.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

SIGNATURE_FIELD = "sig"
KEY_ID_FIELD = "key_id"


def canonical_json(payload: dict[str, Any]) -> bytes:
    """Deterministic JSON encoding used for signing and chain digests."""

    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sign_receipt(
    payload: dict[str, Any],
    secret: bytes | str,
    key_id: str = "authority-1",
) -> dict[str, Any]:
    """Return a copy of ``payload`` with ``key_id`` and HMAC ``sig`` added."""

    if isinstance(secret, str):
        secret = secret.encode("utf-8")
    unsigned = {key: value for key, value in payload.items() if key != SIGNATURE_FIELD}
    unsigned[KEY_ID_FIELD] = key_id
    signature = hmac.new(secret, canonical_json(unsigned), hashlib.sha256).hexdigest()
    signed = dict(unsigned)
    signed[SIGNATURE_FIELD] = signature
    return signed


def verify_receipt(
    receipt: dict[str, Any],
    secret: bytes | str | Callable[[str], bytes | str | None] | None = None,
) -> bool:
    """Verify a receipt signature.

    ``secret`` may be a shared secret or a callable mapping ``key_id`` to a
    secret (the authority may rotate keys).  When omitted the receipt's
    ``key_id`` is looked up on the default :class:`ReceiptAuthority`.
    """

    if not isinstance(receipt, dict) or SIGNATURE_FIELD not in receipt:
        return False
    signature = receipt.get(SIGNATURE_FIELD)
    key_id = receipt.get(KEY_ID_FIELD, "authority-1")
    if secret is None:
        secret = _DEFAULT_AUTHORITY_SECRET
    if callable(secret):
        resolved = secret(key_id)
        if resolved is None:
            return False
        secret = resolved
    if isinstance(secret, str):
        secret = secret.encode("utf-8")
    unsigned = {
        key: value for key, value in receipt.items() if key not in (SIGNATURE_FIELD,)
    }
    expected = hmac.new(secret, canonical_json(unsigned), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, str(signature))


_DEFAULT_AUTHORITY_SECRET: bytes = b"gsb1109-62933-demo-authority-secret"


class ReceiptAuthority:
    """External issuance service backed by an in-memory signed receipt store."""

    def __init__(
        self,
        secret: bytes | str = _DEFAULT_AUTHORITY_SECRET,
        key_id: str = "authority-1",
        persistence_path: str | os.PathLike[str] | None = None,
    ) -> None:
        if isinstance(secret, str):
            secret = secret.encode("utf-8")
        self._secret = secret
        self.key_id = key_id
        self._receipts: dict[str, dict[str, Any]] = {}
        self.persistence_path = Path(persistence_path) if persistence_path else None
        if self.persistence_path is not None:
            self.persistence_path.parent.mkdir(parents=True, exist_ok=True)
            if self.persistence_path.exists():
                self._reload()

    def _reload(self) -> None:
        assert self.persistence_path is not None
        with self.persistence_path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                receipt = json.loads(line)
                self._receipts[receipt["id"]] = receipt

    def issue(self, kind: str, receipt_id: str, **fields: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {"kind": kind, "id": receipt_id}
        payload.update(fields)
        receipt = sign_receipt(payload, self._secret, self.key_id)
        if receipt_id in self._receipts:
            raise ValueError(f"duplicate receipt id: {receipt_id}")
        self._receipts[receipt_id] = receipt
        if self.persistence_path is not None:
            with self.persistence_path.open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(receipt, ensure_ascii=False, sort_keys=True) + "\n"
                )
                handle.flush()
                os.fsync(handle.fileno())
        return receipt

    def get(self, receipt_id: str) -> dict[str, Any] | None:
        receipt = self._receipts.get(receipt_id)
        return dict(receipt) if receipt is not None else None

    def require(self, receipt_id: str) -> dict[str, Any]:
        receipt = self.get(receipt_id)
        if receipt is None:
            raise KeyError(f"unknown receipt: {receipt_id}")
        return receipt

    def verify(self, receipt: dict[str, Any]) -> bool:
        return verify_receipt(receipt, self._secret)

    def verification_secret(self) -> bytes:
        return self._secret

    def all_receipts(self) -> list[dict[str, Any]]:
        return [dict(receipt) for receipt in self._receipts.values()]

    def find_authorization(
        self,
        business_source: str,
        issued_at: Any,
        channel: str | None = None,
    ) -> dict[str, Any] | None:
        """Return the signed authorization whose window covers ``issued_at``.

        Window boundaries are half-open ``[valid_from, valid_until)`` and
        are evaluated against the *issuance* timestamp, never arrival time.
        """

        from siteintake.clock import parse_instant

        moment = parse_instant(issued_at)
        if moment is None:
            return None
        for receipt in self._receipts.values():
            if receipt.get("kind") != "authorization":
                continue
            if receipt.get("business_source") != business_source:
                continue
            if channel is not None and receipt.get("channels"):
                if channel not in receipt["channels"]:
                    continue
            valid_from = parse_instant(receipt["valid_from"])
            valid_until = parse_instant(receipt["valid_until"])
            if valid_from is None or valid_until is None:
                continue
            if valid_from <= moment < valid_until:
                return dict(receipt)
        return None


@dataclass(frozen=True)
class JournalEntry:
    seq: int
    prev_hash: str
    receipt: dict[str, Any]
    entry_hash: str


class ReceiptJournal:
    """Append-only hash-chained JSONL journal for one channel's receipts."""

    GENESIS_HASH = "0" * 64

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self._entries: list[JournalEntry] = []
        self._chain_head = self.GENESIS_HASH
        self._lock = __import__("threading").Lock()

    @classmethod
    def open(
        cls,
        path: str | os.PathLike[str],
        authority: ReceiptAuthority | None = None,
        secret: bytes | str | None = None,
    ) -> "ReceiptJournal":
        """Reopen a journal from disk and fully verify its chain."""

        journal = cls(path)
        if not journal.path.exists():
            raise FileNotFoundError(f"receipt journal not found: {path}")
        with journal.path.open("r", encoding="utf-8") as handle:
            lines = [line for line in handle.read().splitlines() if line.strip()]
        previous = cls.GENESIS_HASH
        for expected_seq, line in enumerate(lines, start=1):
            record = json.loads(line)
            receipt = record["receipt"]
            entry_hash = record["entry_hash"]
            if record["seq"] != expected_seq:
                raise JournalIntegrityError(
                    f"{path}: sequence gap at line {expected_seq}: "
                    f"got seq {record['seq']}"
                )
            if record["prev_hash"] != previous:
                raise JournalIntegrityError(
                    f"{path}: broken chain link at seq {expected_seq}"
                )
            recomputed = cls._hash_entry(expected_seq, previous, receipt)
            if not hmac.compare_digest(recomputed, entry_hash):
                raise JournalIntegrityError(
                    f"{path}: entry hash mismatch at seq {expected_seq}"
                )
            if authority is not None and not authority.verify(receipt):
                raise JournalIntegrityError(
                    f"{path}: bad receipt signature at seq {expected_seq}"
                )
            if secret is not None and not verify_receipt(receipt, secret):
                raise JournalIntegrityError(
                    f"{path}: bad receipt signature at seq {expected_seq}"
                )
            journal._entries.append(
                JournalEntry(expected_seq, previous, receipt, entry_hash)
            )
            previous = entry_hash
        journal._chain_head = previous
        return journal

    @staticmethod
    def _hash_entry(seq: int, prev_hash: str, receipt: dict[str, Any]) -> str:
        material = canonical_json(
            {"seq": seq, "prev_hash": prev_hash, "receipt": receipt}
        )
        return _digest(material)

    def append(self, receipt: dict[str, Any]) -> JournalEntry:
        with self._lock:
            seq = len(self._entries) + 1
            prev_hash = self._chain_head
            entry_hash = self._hash_entry(seq, prev_hash, receipt)
            entry = JournalEntry(seq, prev_hash, dict(receipt), entry_hash)
            self._entries.append(entry)
            self._chain_head = entry_hash
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {
                            "seq": seq,
                            "prev_hash": prev_hash,
                            "receipt": receipt,
                            "entry_hash": entry_hash,
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    )
                    + "\n"
                )
                handle.flush()
                os.fsync(handle.fileno())
            return entry

    def receipts(self) -> list[dict[str, Any]]:
        return [dict(entry.receipt) for entry in self._entries]

    def entries(self) -> list[JournalEntry]:
        return list(self._entries)

    def __len__(self) -> int:
        return len(self._entries)

    @property
    def chain_digest(self) -> str:
        return self._chain_head


class JournalIntegrityError(RuntimeError):
    """Raised when a reopened receipt journal fails chain verification."""


def _cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Reopen and verify a channel receipt journal"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    reopen = sub.add_parser(
        "reopen", help="reopen a JSONL journal and verify its chain"
    )
    reopen.add_argument("--path", required=True)
    reopen.add_argument(
        "--secret-file", help="file containing the HMAC verification secret"
    )
    reopen.add_argument("--channel", default="unknown")
    args = parser.parse_args(argv)

    secret = None
    if args.secret_file:
        secret = Path(args.secret_file).read_bytes()
    journal = ReceiptJournal.open(args.path, secret=secret)
    kinds: dict[str, int] = {}
    for receipt in journal.receipts():
        kinds[receipt.get("kind", "?")] = kinds.get(receipt.get("kind", "?"), 0) + 1
    result = {
        "channel": args.channel,
        "path": str(args.path),
        "entries": len(journal),
        "chain_digest": journal.chain_digest,
        "kinds": kinds,
        "verified": True,
    }
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
