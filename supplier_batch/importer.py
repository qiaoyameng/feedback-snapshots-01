"""High-level supplier batch importer orchestration.

The :class:`SupplierBatchImporter` drives the lifecycle described in the
task scenario:

1. Register an import bundle at a filesystem path. Identity is
   ``(file_id, version)`` - the path is only where the bytes currently live,
   so replacing the file at the same path with a new version starts a new
   edition instead of being treated as a recovery of the old one.
2. Process blocks one by one. Each block is digest-verified, preserved as a
   redoable original, converted strictly, and committed together with its
   receipt.
3. Recover after a restart by reconciling durable receipts and resuming
   unfinished blocks from the preserved originals.
4. Reuse identical-content old blocks for a new version, recording the
   reuse on a new receipt that points at the source receipt.
5. Publish (switch the read-served version pointer) only at quorum.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .bundle import Bundle, digest_content, load_bundle
from .conversion import CatalogRowConverter, RowConverter
from .errors import BlockConversionError
from .store import BatchStore, new_id, receipt_id_for


@dataclass
class BlockResult:
    """Outcome of processing one block delivery."""

    ok: bool
    outcome: str
    file_id: str
    version: str
    block_id: str
    digest: str | None = None
    receipt_id: str | None = None
    source_receipt_id: str | None = None
    row_count: int = 0
    error: str | None = None
    pending_id: str | None = None
    publish: dict[str, Any] | None = None
    note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "outcome": self.outcome,
            "file_id": self.file_id,
            "version": self.version,
            "block_id": self.block_id,
            "digest": self.digest,
            "receipt_id": self.receipt_id,
            "source_receipt_id": self.source_receipt_id,
            "row_count": self.row_count,
            "error": self.error,
            "pending_id": self.pending_id,
            "publish": self.publish,
        }


@dataclass
class RecoveryReport:
    """Reconciliation result produced after (re)starting the importer."""

    run_id: str
    confirmed: list[dict[str, Any]] = field(default_factory=list)
    unconfirmed: list[dict[str, Any]] = field(default_factory=list)
    redoable: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "confirmed": self.confirmed,
            "unconfirmed": self.unconfirmed,
            "redoable": self.redoable,
        }


class SupplierBatchImporter:
    """Durable, idempotent supplier block import pipeline."""

    def __init__(
        self,
        db_path: str | Path,
        archive_dir: str | Path,
        converter: RowConverter | None = None,
        auto_publish: bool = True,
        crash_after_commit: Callable[[BlockResult], None] | None = None,
    ):
        self.db_path = Path(db_path)
        self.archive_dir = Path(archive_dir)
        self.converter: RowConverter = converter or CatalogRowConverter()
        self.auto_publish = auto_publish
        self.crash_after_commit = crash_after_commit
        self.store = BatchStore(self.db_path, self.archive_dir)

    def close(self) -> None:
        self.store.close()

    def __enter__(self) -> "SupplierBatchImporter":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    # -- file / bundle intake ----------------------------------------------

    def register_file(self, path: str | Path) -> Bundle:
        """Parse and register an import file, preserving its original bytes."""
        path = Path(path)
        bundle = load_bundle(path)
        self.store.archive_original_file(
            bundle.file_id, bundle.version, path.name, bundle.raw_bytes
        )
        self.store.upsert_file(bundle.file_id, str(path.resolve()))
        self.store.register_version(
            file_id=bundle.file_id,
            version=bundle.version,
            path=str(path.resolve()),
            block_order=bundle.block_order,
            expected_digests=bundle.expected_digests,
            manifest_digest=bundle.manifest_digest,
        )
        return bundle

    def import_file(self, path: str | Path) -> list[BlockResult]:
        """Register a bundle file and process every block in order.

        Block conversion/digest failures are captured as failed results and
        persisted as pending records; they do not abort the remaining blocks.
        A crash hook raising after a committed block propagates immediately,
        modeling the outer process losing its success acknowledgement.
        """
        bundle = self.register_file(path)
        results: list[BlockResult] = []
        for block in bundle.blocks:
            result = self.process_block(
                bundle.file_id,
                bundle.version,
                block.block_id,
                rows=block.rows,
                digest=block.digest,
            )
            results.append(result)
        return results

    # -- block processing ---------------------------------------------------

    def process_block(
        self,
        file_id: str,
        version: str,
        block_id: str,
        rows: list[dict[str, Any]],
        digest: str | None = None,
    ) -> BlockResult:
        actual_digest = digest_content(rows)
        sent_digest = digest if digest is not None else actual_digest

        block = self.store.get_block(file_id, version, block_id)
        if block is None:
            self.store.ensure_slot(
                file_id, version, block_id, expected_digest=sent_digest
            )
            block = self.store.get_block(file_id, version, block_id)
        expected_digest = block["expected_digest"] if block else None

        # Preserve the exact received content (including unconvertible values)
        # before any validation or conversion, so the original is redoable.
        self.store.store_blob(
            actual_digest,
            rows,
            origin=(file_id, version, block_id),
        )

        envelope_consistent = sent_digest == actual_digest
        manifest_ok = expected_digest is None or actual_digest == expected_digest
        if not envelope_consistent or not manifest_ok:
            if not envelope_consistent:
                reason = (
                    f"declared digest {str(sent_digest)[:12]} does not match "
                    f"content digest {actual_digest[:12]}"
                )
            else:
                reason = (
                    f"content digest {actual_digest[:12]} does not match manifest "
                    f"expected {str(expected_digest)[:12]} for {version}/{block_id}"
                )
            self.store.record_mismatch(
                file_id=file_id,
                version=version,
                block_id=block_id,
                expected_digest=expected_digest,
                actual_digest=actual_digest,
                error=reason,
            )
            return BlockResult(
                ok=False,
                outcome="digest_mismatch",
                file_id=file_id,
                version=version,
                block_id=block_id,
                digest=actual_digest,
                error=reason,
            )

        # Idempotent redrive: the exact coordinate + content already has a
        # confirming receipt. The committed rows/receipt are never duplicated.
        existing = self.store.receipt_for_coordinate(
            file_id, version, block_id, actual_digest
        )
        if existing is not None:
            self.store.record_already_confirmed_delivery(
                file_id=file_id,
                version=version,
                block_id=block_id,
                digest=actual_digest,
                receipt_id=existing["receipt_id"],
            )
            result = BlockResult(
                ok=True,
                outcome="already_confirmed",
                file_id=file_id,
                version=version,
                block_id=block_id,
                digest=actual_digest,
                receipt_id=existing["receipt_id"],
                source_receipt_id=existing["source_receipt_id"],
                row_count=existing["row_count"],
                note=existing.get("note"),
            )
            # A restarted redrive may be the first call after a crash that
            # happened between the final block commit and the publish switch;
            # let quorum-driven publishing recover that switch.
            self._maybe_publish(result)
            return result

        # Cross-version reuse: the manifest for this edition expects content
        # whose digest was already confirmed by an earlier block of the same
        # stable file. Reuse the old block; record a new receipt that links
        # back to the source receipt for audit.
        source = self.store.find_source_processed_receipt(
            file_id, actual_digest, coordinate=(version, block_id)
        )
        if source is not None:
            receipt_id = receipt_id_for(file_id, version, block_id, actual_digest)
            row_keys = json.loads(source["row_keys_json"])
            self.store.commit_confirmation(
                file_id=file_id,
                version=version,
                block_id=block_id,
                digest=actual_digest,
                action="reused",
                receipt_id=receipt_id,
                row_keys=row_keys,
                landing_rows=[],
                source_receipt_id=source["receipt_id"],
                note=(
                    f"reused confirmed block {source['version']}/{source['block_id']} "
                    f"receipt {source['receipt_id']} with identical digest"
                ),
                delivery_outcome="reused",
                matches_manifest=True,
            )
            result = BlockResult(
                ok=True,
                outcome="reused",
                file_id=file_id,
                version=version,
                block_id=block_id,
                digest=actual_digest,
                receipt_id=receipt_id,
                source_receipt_id=source["receipt_id"],
                row_count=len(row_keys),
            )
            self._after_commit_hook(result)
            self._maybe_publish(result)
            return result

        # Fresh processing: strict conversion first. A conversion failure must
        # not write business rows or a success receipt; the raw payload is
        # kept in the pending queue with the original bad value.
        try:
            converted_rows = self.converter.convert_rows(rows, block_id)
        except BlockConversionError as exc:
            pending_id = self.store.record_failure(
                file_id=file_id,
                version=version,
                block_id=block_id,
                digest=actual_digest,
                original_payload=rows,
                error=str(exc),
                bad_field=exc.field,
                bad_value=exc.value,
            )
            return BlockResult(
                ok=False,
                outcome="conversion_failed",
                file_id=file_id,
                version=version,
                block_id=block_id,
                digest=actual_digest,
                error=str(exc),
                pending_id=pending_id,
            )

        key_field = getattr(self.converter, "key", "sku")
        receipt_id = receipt_id_for(file_id, version, block_id, actual_digest)
        row_keys = [str(row[key_field]) for row in converted_rows]
        landing_rows = []
        for row in converted_rows:
            landing_rows.append(
                {
                    "file_id": file_id,
                    "version": version,
                    "block_id": block_id,
                    "receipt_id": receipt_id,
                    "item_key": str(row[key_field]),
                    "name": row.get("name"),
                    "price": row.get("price"),
                    "qty": row.get("qty"),
                    "row_json": json.dumps(row, ensure_ascii=False, sort_keys=True),
                    "change_type": "insert",
                }
            )

        self.store.commit_confirmation(
            file_id=file_id,
            version=version,
            block_id=block_id,
            digest=actual_digest,
            action="processed",
            receipt_id=receipt_id,
            row_keys=row_keys,
            landing_rows=landing_rows,
            source_receipt_id=None,
            note=None,
            delivery_outcome="processed",
            matches_manifest=True,
        )
        result = BlockResult(
            ok=True,
            outcome="processed",
            file_id=file_id,
            version=version,
            block_id=block_id,
            digest=actual_digest,
            receipt_id=receipt_id,
            row_count=len(row_keys),
        )
        self._after_commit_hook(result)
        self._maybe_publish(result)
        return result

    def _after_commit_hook(self, result: BlockResult) -> None:
        if self.crash_after_commit is not None:
            self.crash_after_commit(result)

    def _maybe_publish(self, result: BlockResult) -> None:
        if not self.auto_publish or not result.ok:
            return
        version_row = self.store.get_version(result.file_id, result.version)
        if (
            version_row is not None
            and version_row["status"] == "published"
            and self.store.published_version(result.file_id) == result.version
        ):
            return
        complete, _checks = self.store.quorum_status(result.file_id, result.version)
        if complete:
            report = self.publish(result.file_id, result.version)
            result.publish = report

    # -- recovery -----------------------------------------------------------

    def recover(self, run_id: str | None = None) -> RecoveryReport:
        """Reconcile durable state after a restart.

        Confirmed receipts (including a block whose commit survived an outer
        ack loss) are reported as confirmed and are never reprocessed. Blocks
        without a receipt are listed as unconfirmed/redoable from their
        preserved originals.
        """
        run_id = run_id or new_id("RUN")
        report = RecoveryReport(run_id=run_id)
        for file_row in self.store._dicts(
            "SELECT * FROM sb_files ORDER BY created_at, rowid"
        ):
            file_id = file_row["file_id"]
            for version_row in self.store.list_versions(file_id):
                version = version_row["version"]
                for block in self.store.list_blocks(file_id, version):
                    receipt = (
                        self.store.receipt_by_id(block["last_receipt_id"])
                        if block["last_receipt_id"]
                        else None
                    )
                    if block["status"] == "confirmed" and receipt is not None:
                        entry = {
                            "file_id": file_id,
                            "version": version,
                            "block_id": block["block_id"],
                            "receipt_id": receipt["receipt_id"],
                            "action": receipt["action"],
                            "digest": receipt["digest"],
                            "row_count": receipt["row_count"],
                        }
                        report.confirmed.append(entry)
                        self.store.add_recovery_event(
                            run_id=run_id,
                            kind="confirmed_committed",
                            file_id=file_id,
                            version=version,
                            block_id=block["block_id"],
                            receipt_id=receipt["receipt_id"],
                            detail=(
                                f"durable receipt {receipt['receipt_id']} "
                                f"({receipt['action']}) reconciled after restart"
                            ),
                        )
                    else:
                        entry = {
                            "file_id": file_id,
                            "version": version,
                            "block_id": block["block_id"],
                            "status": block["status"],
                            "expected_digest": block["expected_digest"],
                            "received_digest": block["received_digest"],
                            "last_error": block["last_error"],
                        }
                        report.unconfirmed.append(entry)
                        redo_digest = (
                            block["received_digest"] or block["expected_digest"]
                        )
                        if redo_digest is not None:
                            blob_path = (
                                self.archive_dir / "blobs" / f"{redo_digest}.json"
                            )
                            blob_in_db = self.store._one(
                                "SELECT digest FROM sb_content_blobs WHERE digest = ?",
                                (redo_digest,),
                            )
                            if blob_in_db is not None or blob_path.exists():
                                report.redoable.append(
                                    {
                                        **entry,
                                        "redo_source": str(blob_path),
                                    }
                                )
                        self.store.add_recovery_event(
                            run_id=run_id,
                            kind="block_awaiting_redo",
                            file_id=file_id,
                            version=version,
                            block_id=block["block_id"],
                            detail=block["last_error"],
                        )
        return report

    def redo_unconfirmed_from_blobs(
        self, file_id: str, version: str
    ) -> list[BlockResult]:
        """Re-drive every unconfirmed block from its preserved content blob."""
        results: list[BlockResult] = []
        for block in self.store.list_blocks(file_id, version):
            if block["status"] == "confirmed":
                continue
            digest = block["received_digest"] or block["expected_digest"]
            if digest is None:
                continue
            payload = self.store.load_blob_payload(digest)
            if not isinstance(payload, list):
                continue
            results.append(
                self.process_block(
                    file_id, version, block["block_id"], rows=payload, digest=digest
                )
            )
        return results

    # -- publishing and reads ----------------------------------------------

    def publish(self, file_id: str, version: str) -> dict[str, Any]:
        return self.store.promote_version(file_id, version)

    def published_version(self, file_id: str) -> str | None:
        return self.store.published_version(file_id)

    def published_rows(self, file_id: str) -> list[dict[str, Any]]:
        return self.store.published_items(file_id)

    def view_version(self, file_id: str, version: str) -> dict[str, Any]:
        """Return an immutable, audit-friendly view of one edition's rows.

        Works for any version, including versions that have not been published
        yet and versions superseded by a newer one, so the previously
        published edition stays inspectable during a new version's assembly.
        """
        version_row = self.store.get_version(file_id, version)
        if version_row is None:
            raise KeyError(f"unknown version {file_id}/{version}")
        blocks = [
            {
                "block_id": block["block_id"],
                "status": block["status"],
                "expected_digest": block["expected_digest"],
                "received_digest": block["received_digest"],
                "receipt_id": block["last_receipt_id"],
                "last_error": block["last_error"],
            }
            for block in self.store.list_blocks(file_id, version)
        ]
        return {
            "file_id": file_id,
            "version": version,
            "status": version_row["status"],
            "path": version_row["path"],
            "blocks": blocks,
            "rows": self.store.assemble_version_rows(file_id, version),
            "pending": [
                record for record in self.store.pending_records(file_id, version)
            ],
        }

    # -- audit / receipts ---------------------------------------------------

    def receipts(
        self, file_id: str | None = None, version: str | None = None
    ) -> list[dict]:
        receipts = self.store.list_receipts(file_id, version)
        for receipt in receipts:
            receipt["row_keys"] = json.loads(receipt["row_keys_json"])
        return receipts

    def reuse_audit(self, file_id: str) -> list[dict]:
        entries = self.store.reuse_entries(file_id)
        for entry in entries:
            entry["row_keys"] = json.loads(entry["row_keys_json"])
        return entries

    def pending_records(
        self, file_id: str | None = None, version: str | None = None
    ) -> list[dict]:
        return self.store.pending_records(file_id, version)

    def audit_report(self, file_id: str) -> dict[str, Any]:
        """Collect everything needed to review receipts and version changes."""
        receipts = self.receipts(file_id)
        for receipt in receipts:
            receipt["rows"] = self.store.receipt_landing_rows(receipt["receipt_id"])
        publish_events = self.store.publish_events(file_id)
        for event in publish_events:
            event["changes"] = self.store.publish_changes(event["event_id"])
        return {
            "file_id": file_id,
            "published_version": self.published_version(file_id),
            "versions": self.store.list_versions(file_id),
            "receipts": receipts,
            "reuse": self.reuse_audit(file_id),
            "pending": self.pending_records(file_id),
            "deliveries": self.store.deliveries(file_id),
            "recovery_events": self.store.recovery_events(),
            "publish_events": publish_events,
            "published_items": self.published_rows(file_id),
        }
