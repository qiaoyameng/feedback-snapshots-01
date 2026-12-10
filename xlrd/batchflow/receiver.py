"""The actual downstream receiving station with persistent batch receipts."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from .model import (
    SCHEMA_RECEIPT,
    Receipt,
    append_jsonl,
    atomic_write_json,
    read_jsonl,
    safe_name,
    utc_now_iso,
)


class FileReceiver:
    """A real directory-backed receiving station.

    Accepted batches are copied under ``packages/<batch_id>/<digest>/`` and a
    durable ``receipts/<batch_id>.json`` is atomically published.  Every
    acceptance (including duplicate attempts and re-accepts) is appended to
    ``receipt_history.jsonl``.  Recovery queries :meth:`query` before resending
    so an in-doubt batch is never delivered twice on the delivery list.
    """

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.receipts_dir = self.root / "receipts"
        self.packages_dir = self.root / "packages"
        self.history_path = self.root / "receipt_history.jsonl"
        self.receipts_dir.mkdir(parents=True, exist_ok=True)
        self.packages_dir.mkdir(parents=True, exist_ok=True)

    def receipt_path(self, batch_id: str) -> Path:
        return self.receipts_dir / ("%s.json" % safe_name(batch_id, "batch"))

    def query(self, batch_id: str) -> dict[str, Any] | None:
        path = self.receipt_path(batch_id)
        if not path.exists():
            return None
        from .model import read_json

        return read_json(path)

    def query_receipt(self, batch_id: str) -> Receipt | None:
        data = self.query(batch_id)
        return Receipt.from_dict(data) if data else None

    def all_receipts(self) -> list[dict[str, Any]]:
        receipts = []
        for path in sorted(self.receipts_dir.glob("*.json")):
            from .model import read_json

            data = read_json(path)
            if isinstance(data, dict):
                receipts.append(data)
        return receipts

    def history(self) -> list[dict[str, Any]]:
        return read_jsonl(self.history_path)

    def accept_count(self, batch_id: str | None = None,
                     event: str = "accepted") -> int:
        total = 0
        for record in self.history():
            if record.get("event") != event:
                continue
            if batch_id is None or record.get("batch_id") == batch_id:
                total += 1
        return total

    def receive(self, package_dir: str | Path, *, batch_id: str,
                digest: str | None = None, dispatch_id: str | None = None,
                resend: bool = False, page_count: int | None = None) -> Receipt:
        package = Path(package_dir)
        bundle_path = package / "bundle.json"
        if not bundle_path.exists():
            raise FileNotFoundError("Delivery package is missing bundle.json: %s" % package)

        if digest is None:
            from .model import sha256_file

            digest = sha256_file(bundle_path)

        existing = self.query(batch_id)
        if existing is not None and existing.get("digest") == digest:
            receipt = Receipt.from_dict(existing)
            receipt.duplicate = True
            receipt.dispatch_id = dispatch_id or receipt.dispatch_id
            append_jsonl(self.history_path, {
                "ts": utc_now_iso(),
                "event": "duplicate-delivery",
                "batch_id": batch_id,
                "digest": digest,
                "dispatch_id": dispatch_id,
                "receipt_id": receipt.receipt_id,
            })
            return receipt

        bundle = {}
        try:
            import json

            bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
        except Exception:
            bundle = {}
        if page_count is None:
            page_count = int(bundle.get("page_count", len(bundle.get("pages", []))) or 0)

        digest_tag = digest.split(":", 1)[-1][:12]
        version_dir = self.packages_dir / safe_name(batch_id, "batch") / digest_tag
        if version_dir.exists():
            shutil.rmtree(version_dir)
        version_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(package, version_dir)

        receipt_id = "RCP-%s-%s" % (safe_name(batch_id, "batch"), digest_tag)
        receipt = Receipt(
            batch_id=batch_id,
            receipt_id=receipt_id,
            digest=digest,
            page_count=page_count,
            accepted_at=utc_now_iso(),
            package_path=str(version_dir),
            dispatch_id=dispatch_id,
            duplicate=False,
            resend=bool(resend or bundle.get("resend", False)),
        )
        receipt_record = {
            "schema": SCHEMA_RECEIPT,
            **receipt.to_dict(),
        }
        atomic_write_json(self.receipt_path(batch_id), receipt_record)
        append_jsonl(self.history_path, {
            "ts": receipt.accepted_at,
            "event": "accepted",
            "batch_id": batch_id,
            "receipt_id": receipt.receipt_id,
            "digest": digest,
            "page_count": page_count,
            "dispatch_id": dispatch_id,
            "resend": receipt.resend,
            "package_path": str(version_dir),
        })
        return receipt
