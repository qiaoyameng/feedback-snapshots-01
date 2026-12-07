"""Supplier batch import workflow built on top of sqlite-utils.

The package implements the durable, idempotent import pipeline described by
the GSB1109-PERSONAL-62849 scenario:

* A supplier import file is a bundle of small blocks. Every block carries a
  stable file id (``file_id``), a content edition (``version``), a block id
  (``block_id``) and a content digest.
* Original block payloads and the original import file are preserved on disk
  and in SQLite so a failed block can be redone.
* Business rows and the processing receipt are committed in one
  ``sqlite_utils.Database.atomic()`` transaction.
* A new version may reuse an already confirmed block when its digest is
  identical; every reuse is recorded on the new version's receipt with a
  pointer to the source receipt.
* The published (read-served) version pointer moves to a new version only
  after every block of that version has a confirming receipt matching the
  authoritative manifest digest (the complete set / 齐件).
"""

from .bundle import (
    Bundle,
    BlockSpec,
    canonical_json,
    digest_content,
    load_bundle,
    write_bundle,
)
from .conversion import BlockConversionError, StrictSchemaConverter, CatalogRowConverter
from .errors import (
    BundleFormatError,
    DigestMismatchError,
    OuterAckLost,
    QuorumNotComplete,
    SupplierBatchError,
)
from .importer import BlockResult, RecoveryReport, SupplierBatchImporter
from .store import BatchStore

__all__ = [
    "Bundle",
    "BlockSpec",
    "canonical_json",
    "digest_content",
    "load_bundle",
    "write_bundle",
    "BlockConversionError",
    "StrictSchemaConverter",
    "CatalogRowConverter",
    "BundleFormatError",
    "DigestMismatchError",
    "OuterAckLost",
    "QuorumNotComplete",
    "SupplierBatchError",
    "BlockResult",
    "RecoveryReport",
    "SupplierBatchImporter",
    "BatchStore",
]

__version__ = "1.0.0"
