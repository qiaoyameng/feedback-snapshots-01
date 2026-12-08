"""离线封存试办工具。

对 fsspec 本地缓存（``filecache`` / ``simplecache`` 整件与
``blockcache`` / ``cached`` 的 mmap 稀疏分块）做离线核验、版本裁决与
封存，全程只读缓存、分块流式处理，不复制整套缓存，额外内存有上界。
"""

from .archive import (
    MANIFEST_NAME,
    ArchiveOutcome,
    MissingRangeError,
    OfflineArchiveReader,
    clone_file,
    hash_file,
    materialize_archive,
)
from .audit import (
    AuditResult,
    BlockClaim,
    Conflict,
    audit_file,
    data_extents,
    find_cache_files,
    read_cache_metadata,
    stream_digest,
)
from .receipts import Receipt, ReceiptRange, load_receipts

__all__ = [
    "ArchiveOutcome",
    "AuditResult",
    "BlockClaim",
    "Conflict",
    "MANIFEST_NAME",
    "MissingRangeError",
    "OfflineArchiveReader",
    "Receipt",
    "ReceiptRange",
    "audit_file",
    "clone_file",
    "data_extents",
    "find_cache_files",
    "hash_file",
    "load_receipts",
    "materialize_archive",
    "read_cache_metadata",
    "stream_digest",
]
