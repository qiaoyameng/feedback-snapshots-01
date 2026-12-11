"""Reopenable status receipts for the structured report exit.

A receipt is the durable, JSON-serializable state envelope handed out by the
new analyzer.  It is identity-bound by its own ``receipt_id``: parallel exports
with byte-identical numbers still receive distinct receipts, and reopening a
receipt always resolves through that id (or its exact file path), never through
a content hash or a shared "last report" slot.
"""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import tempfile
from dataclasses import dataclass, field
from typing import Any, Optional

from .model import (
    EXIT_STRUCTURED,
    RECEIPT_SCHEMA_VERSION,
    canonical_json,
    new_export_id,
    new_receipt_id,
    utc_now_iso,
)


class ReceiptIdentityError(KeyError):
    """Raised when a reopened receipt does not match its lookup identity."""


@dataclass
class StatusReceipt:
    receipt_id: str = field(default_factory=new_receipt_id)
    export_id: str = field(default_factory=new_export_id)
    schema_version: int = RECEIPT_SCHEMA_VERSION
    exit: str = EXIT_STRUCTURED
    created_at: str = field(default_factory=utc_now_iso)
    source: dict[str, Any] = field(default_factory=dict)
    snapshot: dict[str, Any] = field(default_factory=dict)
    groups: dict[str, dict[str, Any]] = field(default_factory=dict)
    pages: list[dict[str, Any]] = field(default_factory=list)
    batch: Optional[dict[str, Any]] = None
    status: str = "complete"

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "export_id": self.export_id,
            "schema_version": self.schema_version,
            "exit": self.exit,
            "created_at": self.created_at,
            "source": self.source,
            "snapshot": self.snapshot,
            "groups": self.groups,
            "pages": self.pages,
            "batch": self.batch,
            "status": self.status,
        }

    def to_json(self, indent: Optional[int] = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent, sort_keys=False)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StatusReceipt":
        if data.get("schema_version") != RECEIPT_SCHEMA_VERSION:
            raise ReceiptIdentityError(
                f"Unsupported receipt schema version: {data.get('schema_version')!r}"
            )
        return cls(
            receipt_id=data["receipt_id"],
            export_id=data.get("export_id", new_export_id()),
            schema_version=data["schema_version"],
            exit=data.get("exit", EXIT_STRUCTURED),
            created_at=data.get("created_at", utc_now_iso()),
            source=data.get("source", {}),
            snapshot=data.get("snapshot", {}),
            groups=data.get("groups", {}),
            pages=data.get("pages", []),
            batch=data.get("batch"),
            status=data.get("status", "complete"),
        )

    @classmethod
    def load(cls, path: os.PathLike[str] | str) -> "StatusReceipt":
        with open(path, "r", encoding="utf-8") as handle:
            return cls.from_dict(json.load(handle))

    def write(self, directory: os.PathLike[str] | str) -> pathlib.Path:
        directory_path = pathlib.Path(directory)
        directory_path.mkdir(parents=True, exist_ok=True)
        return self.write_to(directory_path / f"{self.receipt_id}.json")

    def write_to(self, target: os.PathLike[str] | str) -> pathlib.Path:
        target_path = pathlib.Path(target)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        payload = self.to_json()
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{target_path.name}.", suffix=".tmp", dir=str(target_path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target_path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise
        return target_path

    def group(self, group_id: str) -> dict[str, Any]:
        return self.groups[group_id]

    def content_fingerprint(self) -> str:
        """Audit-only hash of the numeric payload; never used as identity."""
        return canonical_json({"groups": self.groups, "pages": self.pages})[:16]


class ReceiptStore:
    """File-backed receipt store keyed strictly by ``receipt_id``."""

    def __init__(self, directory: os.PathLike[str] | str) -> None:
        self.directory = pathlib.Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)

    def path_for(self, receipt_id: str) -> pathlib.Path:
        if not receipt_id.startswith("rcpt_") or "/" in receipt_id or ".." in receipt_id:
            raise ReceiptIdentityError(f"Invalid receipt id: {receipt_id!r}")
        return self.directory / f"{receipt_id}.json"

    def save(self, receipt: StatusReceipt) -> pathlib.Path:
        return receipt.write(self.directory)

    def load(self, receipt_id: str) -> StatusReceipt:
        path = self.path_for(receipt_id)
        receipt = StatusReceipt.load(path)
        if receipt.receipt_id != receipt_id:
            raise ReceiptIdentityError(
                f"Receipt file {path.name} claims id {receipt.receipt_id!r}"
            )
        return receipt

    def load_path(self, path: os.PathLike[str] | str) -> StatusReceipt:
        receipt = StatusReceipt.load(path)
        expected = pathlib.Path(path).stem
        if receipt.receipt_id != expected:
            raise ReceiptIdentityError(
                f"Receipt path {path} does not match receipt id {receipt.receipt_id!r}"
            )
        return receipt

    def list_receipt_ids(self) -> list[str]:
        return sorted(
            path.stem
            for path in self.directory.glob("rcpt_*.json")
            if path.is_file()
        )


class ReceiptRegistry:
    """In-process identity registry used by parallel exports.

    Two exports may produce identical values; the registry binds each receipt
    object to its own id and refuses to alias one id to another receipt.
    """

    def __init__(self) -> None:
        self._by_id: dict[str, StatusReceipt] = {}
        self._by_export: dict[str, str] = {}

    def bind(self, receipt: StatusReceipt) -> StatusReceipt:
        existing = self._by_id.get(receipt.receipt_id)
        if existing is not None and existing is not receipt:
            raise ReceiptIdentityError(
                f"Receipt id {receipt.receipt_id} is already bound to another receipt"
            )
        export_owner = self._by_export.get(receipt.export_id)
        if export_owner is not None and export_owner != receipt.receipt_id:
            raise ReceiptIdentityError(
                f"Export id {receipt.export_id} is bound to {export_owner}"
            )
        self._by_id[receipt.receipt_id] = receipt
        self._by_export[receipt.export_id] = receipt.receipt_id
        return receipt

    def get(self, receipt_id: str) -> StatusReceipt:
        return self._by_id[receipt_id]

    def get_for_export(self, export_id: str) -> StatusReceipt:
        return self._by_id[self._by_export[export_id]]

    def __len__(self) -> int:
        return len(self._by_id)
