"""Incoming-file registration with same-period duplicate detection."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Optional

from .models import Receipt


class InboxRegistry:
    """Register incoming files keyed by ``(period, content sha256)``.

    A repeated delivery of the same old file in the same claims period is a
    duplicate and is counted once: later receipts still appear in the inbox
    log with ``duplicate_of`` set, but they never create another ledger
    batch.
    """

    def __init__(self) -> None:
        self.receipts: list[Receipt] = []
        self._unique_keys: dict[tuple[str, str], str] = {}

    @staticmethod
    def digest_bytes(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    @staticmethod
    def digest_file(path: str | Path) -> tuple[str, int]:
        data = Path(path).read_bytes()
        return hashlib.sha256(data).hexdigest(), len(data)

    def register(
        self,
        *,
        receipt_id: str,
        file_name: str,
        period: str,
        received_at: str,
        data: Optional[bytes] = None,
        path: Optional[str | Path] = None,
    ) -> Receipt:
        if data is not None:
            digest = self.digest_bytes(data)
            byte_count = len(data)
        elif path is not None:
            digest, byte_count = self.digest_file(path)
        else:
            raise ValueError("register requires data or path")

        key = (period, digest)
        duplicate_of = self._unique_keys.get(key)
        if duplicate_of is None:
            self._unique_keys[key] = receipt_id
            receipt = Receipt(
                receipt_id=receipt_id,
                file_name=file_name,
                sha256=digest,
                period=period,
                received_at=received_at,
                byte_count=byte_count,
                duplicate_of=None,
            )
        else:
            receipt = Receipt(
                receipt_id=receipt_id,
                file_name=file_name,
                sha256=digest,
                period=period,
                received_at=received_at,
                byte_count=byte_count,
                duplicate_of=duplicate_of,
            )
        self.receipts.append(receipt)
        return receipt

    @property
    def unique_count(self) -> int:
        return len(self._unique_keys)

    def duplicates(self) -> list[Receipt]:
        return [receipt for receipt in self.receipts if receipt.is_duplicate]
