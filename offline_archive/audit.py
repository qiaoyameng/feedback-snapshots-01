"""离线缓存审计与版本裁决。

输入是若干个 fsspec 缓存目录（``filecache`` / ``simplecache`` 的整件，或
``blockcache`` / ``cached`` 的 mmap 稀疏分块），输出每个字节范围的裁决：

- 有且仅有一个一致版本、且与回执相符 => 已见证（verified）；
- 多个副本内容不一致，或回执之间互相矛盾 => 矛盾（conflict），附可定位
  原件（目录、文件名、块宽、块号、各自 sha256）与待核结论；
- 所有副本在该处都是稀疏洞或被截断 => 缺证（missing），精确给出尚需查的
  字节范围，绝不把洞里的零当作有效数据；
- 其余单版本、无矛盾的范围 => 可继续使用（safe）。

所有哈希都按固定块长流式 ``pread`` 完成，不把任何文件整体读入内存，也不
复制整套缓存；内存上界约为块长的常数倍。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
from bisect import bisect_right
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from .receipts import Receipt, ReceiptRange

try:
    from fsspec.implementations.cache_mapper import create_cache_mapper
except ImportError:  # pragma: no cover - 允许工具脱离 fsspec 单独取用
    create_cache_mapper = None

DEFAULT_CHUNK_SIZE = 4 * 1024 * 1024
METADATA_FILENAME = "cache"

Opener = Callable[[str, int], int]

STATUS_MISSING = "missing"
STATUS_CONFLICT = "conflict"
STATUS_CONSISTENT = "consistent"
STATUS_VERIFIED = "verified"


def _default_opener(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_RDONLY)


@dataclass
class BlockClaim:
    """一个副本对 ``[start, end)`` 的内容主张。"""

    copy_id: int
    source: str
    blocksize: int | None
    block_number: int | None
    start: int
    end: int


@dataclass
class CopyInfo:
    """一份缓存副本的静态信息与实测数据范围。"""

    copy_id: int
    storage: str
    data_file: str
    kind: str
    blocksize: int | None
    meta_size: int | None
    actual_size: int
    extents: list[tuple[int, int]]
    holes: list[tuple[int, int, str]]
    sparse_detection: bool
    uid: str = ""

    @property
    def label(self) -> str:
        return (
            f"{os.path.basename(self.storage.rstrip(os.sep))}/"
            f"{os.path.basename(self.data_file)}"
        )


@dataclass
class Conflict:
    """一处可定位的内容矛盾。"""

    start: int
    end: int
    kind: str
    evidence: list[dict[str, Any]]
    conclusion: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "start": self.start,
            "end": self.end,
            "kind": self.kind,
            "evidence": self.evidence,
            "conclusion": self.conclusion,
        }


@dataclass
class AuditResult:
    """单条原件路径的审计结论。"""

    path: str
    size: int
    size_inferred: bool
    copies: list[CopyInfo]
    claims: list[BlockClaim]
    segment_status: dict[int, str]
    segment_digests: dict[int, str]
    segment_provider: dict[int, int]
    segments: list[tuple[int, int]]
    missing: list[tuple[int, int]]
    holes: list[dict[str, Any]]
    conflicts: list[Conflict]
    receipt_checks: list[dict[str, Any]]
    verified: list[tuple[int, int]] = field(default_factory=list)
    safe: list[tuple[int, int]] = field(default_factory=list)
    whole_file_digest: str | None = None

    @property
    def complete(self) -> bool:
        """全长均有单版本数据、无矛盾且回执全部吻合时为 True。"""

        return bool(self.copies) and not self.missing and not self.conflicts

    def coverage(self) -> list[tuple[int, int]]:
        """实际存在数据（非洞）的全部范围，并集。"""

        intervals = sorted(
            (start, min(end, self.size))
            for copy in self.copies
            for start, end in copy.extents
            if start < self.size
        )
        return _merge_intervals(intervals)

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "size": self.size,
            "size_inferred": self.size_inferred,
            "complete": self.complete,
            "whole_file_digest": self.whole_file_digest,
            "verified": [list(r) for r in self.verified],
            "safe": [list(r) for r in self.safe],
            "missing": [list(r) for r in self.missing],
            "holes": self.holes,
            "conflicts": [c.to_dict() for c in self.conflicts],
            "receipt_checks": self.receipt_checks,
            "segments": [
                {
                    "start": start,
                    "end": end,
                    "status": self.segment_status[index],
                    "sha256": self.segment_digests.get(index),
                    "provider": self.copies[
                        self.segment_provider[index]
                    ].label
                    if index in self.segment_provider
                    else None,
                }
                for index, (start, end) in enumerate(self.segments)
            ],
            "copies": [
                {
                    "source": copy.label,
                    "storage": copy.storage,
                    "data_file": copy.data_file,
                    "kind": copy.kind,
                    "blocksize": copy.blocksize,
                    "meta_size": copy.meta_size,
                    "actual_size": copy.actual_size,
                    "sparse_detection": copy.sparse_detection,
                    "extents": [list(e) for e in copy.extents],
                    "uid": copy.uid,
                }
                for copy in self.copies
            ],
        }


def _merge_intervals(
    intervals: Sequence[tuple[int, int]],
) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for start, end in sorted(intervals):
        start = max(start, 0)
        end = max(end, start)
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def _group_by_status(
    segments: Sequence[tuple[int, int]],
    status: dict[int, str],
    wanted: str,
) -> list[tuple[int, int]]:
    picked = [seg for index, seg in enumerate(segments) if status.get(index) == wanted]
    return _merge_intervals(picked)


def read_cache_metadata(
    storage_dirs: Sequence[str], metadata_name: str = METADATA_FILENAME
) -> dict[str, list[dict[str, Any]]]:
    """读取各缓存目录的 fsspec ``cache`` 元数据，按原件路径汇总。

    返回 ``{path: [detail, ...]}``，每个 detail 额外带来源目录
    ``_storage`` 字段；缺失或损坏的元数据按空处理，不让单个坏目录中断
    整次审计。
    """

    details: dict[str, list[dict[str, Any]]] = {}
    for storage in storage_dirs:
        meta_path = os.path.join(storage, metadata_name)
        if not os.path.exists(meta_path):
            continue
        try:
            with open(meta_path, encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        for path, detail in payload.items():
            if not isinstance(detail, dict) or "fn" not in detail:
                continue
            entry = dict(detail)
            entry["_storage"] = storage
            details.setdefault(str(path), []).append(entry)
    return details


def find_cache_files(
    storage_dirs: Sequence[str], metadata_name: str = METADATA_FILENAME
) -> dict[str, list[str]]:
    """扫描目录中的缓存数据文件（排除元数据与 ``.part`` 临时文件）。"""

    found: dict[str, list[str]] = {}
    for storage in storage_dirs:
        if not os.path.isdir(storage):
            continue
        entries = [
            os.path.join(storage, name)
            for name in os.listdir(storage)
            if name != metadata_name
            and not name.startswith(".")
            and not name.endswith(".part")
            and os.path.isfile(os.path.join(storage, name))
        ]
        found[storage] = sorted(entries)
    return found


def stream_digest(
    fd: int,
    start: int,
    end: int,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    hasher: hashlib._Hash | None = None,
) -> tuple[str, int]:
    """流式计算 ``[start, end)`` 的 sha256，返回 (摘要, 实读字节数)。"""

    digest = hasher or hashlib.sha256()
    offset = start
    while offset < end:
        part = os.pread(fd, min(chunk_size, end - offset), offset)
        if not part:
            break
        digest.update(part)
        offset += len(part)
    return digest.hexdigest(), offset - start


def data_extents(
    fd: int, size: int
) -> tuple[list[tuple[int, int]], list[tuple[int, int, str]], bool]:
    """用 SEEK_DATA/SEEK_HOLE 枚举真实写入区间。

    返回 (数据区间, 洞区间[(start,end,reason)], 是否支持稀疏探测)。
    不支持 SEEK_HOLE 的平台退化为整文件数据区间并显式标注，避免把洞中
    的零误判成有效内容。
    """

    if size <= 0:
        return [], [], True
    if not hasattr(os, "SEEK_DATA") or not hasattr(os, "SEEK_HOLE"):
        return [(0, size)], [], False

    extents: list[tuple[int, int]] = []
    holes: list[tuple[int, int, str]] = []
    offset = 0
    try:
        while offset < size:
            data_start = os.lseek(fd, offset, os.SEEK_DATA)
            if data_start >= size:
                holes.append((offset, size, "sparse"))
                break
            if data_start > offset:
                holes.append((offset, data_start, "sparse"))
            data_end = min(os.lseek(fd, data_start, os.SEEK_HOLE), size)
            extents.append((data_start, data_end))
            offset = data_end
    except OSError:
        return [(0, size)], [], False
    return extents, holes, True


_SPARSE_PROBE_CACHE: dict[str, bool] = {}
_PROBE_BLOCK = 64 * 1024


def sparse_supported(directory: str) -> bool:
    """探测目录所在文件系统在“关闭后重开”是否保留稀疏洞。

    某些沙箱/合成文件系统会在文件关闭时把洞整体分配，使 SEEK_HOLE 失效。
    探测结果按目录缓存；失效时调用方必须改用缓存元数据判定实写区，并在
    报告中标注降级，绝不能把全分配文件里的零静默当成原件内容。
    """

    directory = os.path.abspath(directory)
    cached = _SPARSE_PROBE_CACHE.get(directory)
    if cached is not None:
        return cached
    if not hasattr(os, "SEEK_DATA") or not hasattr(os, "SEEK_HOLE"):
        _SPARSE_PROBE_CACHE[directory] = False
        return False
    probe_path = os.path.join(directory, f".sparse-probe-{os.getpid()}")
    try:
        fd = os.open(probe_path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.ftruncate(fd, 2 * _PROBE_BLOCK)
            os.pwrite(fd, b"s" * _PROBE_BLOCK, _PROBE_BLOCK)
        finally:
            os.close(fd)
        fd = os.open(probe_path, os.O_RDONLY)
        try:
            hole_at_zero = os.lseek(fd, 0, os.SEEK_HOLE)
            data_at_zero = os.lseek(fd, 0, os.SEEK_DATA)
            allocated = os.fstat(fd).st_blocks * 512
        finally:
            os.close(fd)
        ok = (
            hole_at_zero == _PROBE_BLOCK
            and data_at_zero == _PROBE_BLOCK
            and allocated < 2 * _PROBE_BLOCK
        )
    except OSError:
        ok = False
    finally:
        with contextlib.suppress(OSError):
            os.remove(probe_path)
    _SPARSE_PROBE_CACHE[directory] = ok
    return ok


def _metadata_extents(
    detail: dict[str, Any] | None,
    actual_size: int,
    declared_size: int,
) -> tuple[list[tuple[int, int]], list[tuple[int, int, str]]]:
    """稀疏探测失效时的回退：以 fsspec 元数据 blocks 为实写权威记录。"""

    blocks = detail.get("blocks") if detail else None
    blocksize = detail.get("blocksize") if detail else None

    if blocks is True or blocks is None or not blocksize:
        extents = [(0, actual_size)] if actual_size > 0 else []
    else:
        intervals = sorted(
            (
                int(b) * int(blocksize),
                min((int(b) + 1) * int(blocksize), declared_size),
            )
            for b in blocks
        )
        extents = [
            (start, min(end, actual_size))
            for start, end in _merge_intervals(intervals)
            if start < actual_size
        ]

    holes: list[tuple[int, int, str]] = []
    cursor = 0
    for start, end in extents:
        if start > cursor:
            holes.append((cursor, start, "metadata-implied-hole"))
        cursor = end
    if cursor < declared_size:
        holes.append((cursor, declared_size, "metadata-implied-hole"))
    return extents, holes


def _extent_index(
    extents: list[tuple[int, int]],
) -> tuple[list[int], list[int]]:
    return [e[0] for e in extents], [e[1] for e in extents]


def _covered(
    starts: list[int], ends: list[int], start: int, end: int
) -> bool:
    """区间 [start, end) 是否完整落在某条数据 extent 内。"""

    idx = bisect_right(starts, start) - 1
    return idx >= 0 and ends[idx] >= end


def _build_copy(
    copy_id: int,
    storage: str,
    data_file: str,
    detail: dict[str, Any] | None,
    declared_size: int | None,
    opener: Opener,
) -> CopyInfo:
    fd = opener(data_file, os.O_RDONLY)
    try:
        actual_size = os.fstat(fd).st_size
        size = declared_size or actual_size
        scan_size = min(size, actual_size)
        if sparse_supported(storage):
            extents, raw_holes, sparse_ok = data_extents(fd, scan_size)
        else:
            extents, raw_holes = _metadata_extents(
                detail, actual_size, size
            )
            sparse_ok = False
    finally:
        os.close(fd)

    holes = list(raw_holes)
    if actual_size < size:
        holes.append((actual_size, size, "truncated"))
    elif declared_size is not None and actual_size > declared_size:
        holes.append((declared_size, actual_size, "beyond-declared-size"))

    blocksize = detail.get("blocksize") if detail else None
    if detail is not None:
        kind = "whole" if detail.get("blocks") is True else "blocks"
    elif sparse_ok and extents == [(0, actual_size)] and actual_size > 0:
        kind = "plain-whole"
    else:
        kind = "unknown"

    return CopyInfo(
        copy_id=copy_id,
        storage=storage,
        data_file=data_file,
        kind=kind,
        blocksize=blocksize,
        meta_size=declared_size,
        actual_size=actual_size,
        extents=extents,
        holes=holes,
        sparse_detection=sparse_ok,
        uid=str(detail.get("uid", "")) if detail else "",
    )


def _claims_for_copy(
    copy: CopyInfo, detail: dict[str, Any] | None, size: int
) -> list[BlockClaim]:
    starts, ends = _extent_index(copy.extents)
    claims: list[BlockClaim] = []
    blocks = detail.get("blocks") if detail else None

    if blocks is True or blocks is None:
        # 整件副本（filecache/simplecache 或无元数据普通文件）：每条真实
        # extent 都是一条主张，洞不在其中
        for index, (start, end) in enumerate(copy.extents):
            end = min(end, size)
            if start < end and _covered(starts, ends, start, end):
                claims.append(
                    BlockClaim(
                        copy_id=copy.copy_id,
                        source=copy.label,
                        blocksize=None,
                        block_number=None if blocks is None else index,
                        start=start,
                        end=end,
                    )
                )
        return claims

    blocksize = copy.blocksize
    if not blocksize or blocksize <= 0:
        return claims
    for block_number in sorted(int(b) for b in blocks):
        start = block_number * blocksize
        end = min(start + blocksize, size)
        if start >= size or start >= end:
            continue
        if not _covered(starts, ends, start, end):
            # 元数据宣称有块，稀疏文件里却没有真实写入：这是洞，丢弃主张
            continue
        claims.append(
            BlockClaim(
                copy_id=copy.copy_id,
                source=copy.label,
                blocksize=blocksize,
                block_number=block_number,
                start=start,
                end=end,
            )
        )
    return claims


def _segments(bounds: set[int], size: int) -> list[tuple[int, int]]:
    ordered = sorted(b for b in bounds if 0 < b < size)
    points = [0, *ordered, size]
    return [(a, b) for a, b in zip(points, points[1:]) if a < b]


def _claim_at(
    claims: Sequence[BlockClaim], start: int
) -> BlockClaim | None:
    idx = bisect_right([c.start for c in claims], start) - 1
    if idx >= 0 and claims[idx].end > start:
        return claims[idx]
    return None


def audit_file(
    path: str,
    storage_dirs: Sequence[str],
    receipts: dict[str, Receipt] | None = None,
    size: int | None = None,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    opener: Opener = _default_opener,
) -> AuditResult:
    """对一个原件路径在多份缓存副本上执行离线审计。

    Parameters
    ----------
    path
        原件逻辑路径（缓存元数据中的 key）。
    storage_dirs
        候选缓存目录，按给定顺序纳入；同名数据文件视为不同副本。
    receipts
        :func:`offline_archive.receipts.load_receipts` 的结果。
    size
        原件全长；缺省时取元数据或文件实际长度的最大值，并标注为推断。
    chunk_size
        每次 ``pread`` 的最大字节数，即额外内存的主要上界参数。
    opener
        可注入的打开函数，便于测试计量真实 I/O。
    """

    storage_dirs = [os.path.abspath(d) for d in storage_dirs]
    metadata = read_cache_metadata(storage_dirs)
    path_details = metadata.get(path, [])
    details_by_file: dict[str, dict[str, Any]] = {}
    explicit: dict[str, list[str]] = {}
    for detail in path_details:
        data_file = os.path.join(detail["_storage"], detail["fn"])
        details_by_file[data_file] = detail
        explicit.setdefault(detail["_storage"], []).append(data_file)

    hashed_name = (
        create_cache_mapper(False)(path)
        if create_cache_mapper is not None
        else None
    )

    candidate_files: list[tuple[str, str]] = []
    for storage in storage_dirs:
        chosen = explicit.get(storage)
        if chosen:
            candidate_files.extend(
                (storage, data_file)
                for data_file in chosen
                if os.path.exists(data_file)
            )
            continue
        # 无元数据目录（如 simplecache）：按 fsspec 缓存命名定位
        candidate_names = []
        if hashed_name is not None:
            candidate_names.append(hashed_name)
        candidate_names.append(os.path.basename(path.rstrip("/")))
        for name in dict.fromkeys(candidate_names):
            data_file = os.path.join(storage, name)
            if os.path.exists(data_file):
                candidate_files.append((storage, data_file))
                break
    if not candidate_files:
        raise FileNotFoundError(
            f"缓存目录中找不到 {path} 的任何副本: {storage_dirs}"
        )

    size_inferred = size is None
    if size is None:
        meta_sizes = [
            int(d["size"])
            for d in metadata.get(path, [])
            if isinstance(d.get("size"), int)
        ]
        actual_sizes = [os.path.getsize(f) for _, f in candidate_files]
        size = max([*meta_sizes, *actual_sizes, 0])

    copies = [
        _build_copy(
            copy_id,
            storage,
            data_file,
            details_by_file.get(data_file),
            size,
            opener,
        )
        for copy_id, (storage, data_file) in enumerate(candidate_files)
    ]

    claims: list[BlockClaim] = []
    for copy in copies:
        claims.extend(
            _claims_for_copy(copy, details_by_file.get(copy.data_file), size)
        )
    claims.sort(key=lambda c: (c.start, c.end, c.copy_id))

    receipt = (receipts or {}).get(path)
    bounds = {0, size}
    for claim in claims:
        bounds.add(claim.start)
        bounds.add(claim.end)
    if receipt:
        for rng in receipt.ranges:
            bounds.add(max(0, min(size, rng.start)))
            bounds.add(max(0, min(size, rng.end)))
    segments = _segments(bounds, size)

    claims_by_copy: dict[int, list[BlockClaim]] = {}
    for copy in copies:
        copy_claims = sorted(
            (c for c in claims if c.copy_id == copy.copy_id),
            key=lambda c: c.start,
        )
        claims_by_copy[copy.copy_id] = copy_claims

    segment_status: dict[int, str] = {}
    segment_digests: dict[int, str] = {}
    segment_provider: dict[int, int] = {}
    conflicts: list[Conflict] = []
    open_fds: dict[str, int] = {}

    def fd_for(copy: CopyInfo) -> int:
        fd = open_fds.get(copy.data_file)
        if fd is None:
            fd = opener(copy.data_file, os.O_RDONLY)
            open_fds[copy.data_file] = fd
        return fd

    try:
        for seg_index, (seg_start, seg_end) in enumerate(segments):
            witnesses: list[dict[str, Any]] = []
            provider_ids: list[int] = []
            for copy in copies:
                claim = _claim_at(claims_by_copy[copy.copy_id], seg_start)
                if claim is None or claim.end < seg_end:
                    continue
                digest, _ = stream_digest(
                    fd_for(copy), seg_start, seg_end, chunk_size
                )
                provider_ids.append(copy.copy_id)
                witnesses.append(
                    {
                        "source": copy.label,
                        "storage": copy.storage,
                        "data_file": copy.data_file,
                        "blocksize": claim.blocksize,
                        "block_number": claim.block_number,
                        "sha256": digest,
                    }
                )

            if not witnesses:
                segment_status[seg_index] = STATUS_MISSING
                continue

            distinct = {w["sha256"] for w in witnesses}
            if len(distinct) > 1:
                segment_status[seg_index] = STATUS_CONFLICT
                conflicts.append(
                    Conflict(
                        start=seg_start,
                        end=seg_end,
                        kind="block-mismatch",
                        evidence=witnesses,
                        conclusion=(
                            f"待核：{len(witnesses)} 份副本在 "
                            f"[{seg_start},{seg_end}) 内容不一致，"
                            "需调取原件同范围仲裁版本"
                        ),
                    )
                )
                continue

            digest = next(iter(distinct))
            segment_status[seg_index] = STATUS_CONSISTENT
            segment_digests[seg_index] = digest
            segment_provider[seg_index] = provider_ids[0]

        receipt_checks = (
            _apply_receipts(
                receipt=receipt,
                segments=segments,
                segment_status=segment_status,
                segment_digests=segment_digests,
                segment_provider=segment_provider,
                claims_by_copy=claims_by_copy,
                copies=copies,
                conflicts=conflicts,
                size=size,
                chunk_size=chunk_size,
                fd_for=fd_for,
            )
            if receipt
            else []
        )
    finally:
        for fd in open_fds.values():
            os.close(fd)

    holes_report = [
        {
            "source": copy.label,
            "data_file": copy.data_file,
            "ranges": [
                [max(0, start), min(end, size)]
                for start, end, reason in copy.holes
                if start < size
            ],
            "reasons": sorted(
                {
                    reason
                    for start, end, reason in copy.holes
                    if start < size
                }
            ),
            "sparse_detection": copy.sparse_detection,
        }
        for copy in copies
        if any(start < size for start, _end, _reason in copy.holes)
    ]

    missing = _group_by_status(segments, segment_status, STATUS_MISSING)
    result = AuditResult(
        path=path,
        size=size,
        size_inferred=size_inferred,
        copies=copies,
        claims=claims,
        segment_status=segment_status,
        segment_digests=segment_digests,
        segment_provider=segment_provider,
        segments=segments,
        missing=missing,
        holes=holes_report,
        conflicts=sorted(conflicts, key=lambda c: (c.start, c.end)),
        receipt_checks=receipt_checks,
        verified=_group_by_status(segments, segment_status, STATUS_VERIFIED),
        safe=_group_by_status(segments, segment_status, STATUS_CONSISTENT),
    )

    if result.complete:
        result.whole_file_digest = _assembled_digest(
            segments=segments,
            segment_provider=segment_provider,
            copies=copies,
            chunk_size=chunk_size,
            opener=opener,
        )
    return result


def _copy_covers(
    copy: CopyInfo,
    claims_by_copy: dict[int, list[BlockClaim]],
    segments: list[tuple[int, int]],
    involved: list[int],
) -> bool:
    """副本是否对涉及的每一段都有完整实写主张（无洞、无截断）。"""

    claims = claims_by_copy[copy.copy_id]
    for i in involved:
        seg_start, seg_end = segments[i]
        claim = _claim_at(claims, seg_start)
        if claim is None or claim.end < seg_end:
            return False
    return True


def _range_digest(
    copy: CopyInfo,
    segments: list[tuple[int, int]],
    involved: list[int],
    start: int,
    end: int,
    chunk_size: int,
    fd_for: Callable[[CopyInfo], int],
) -> tuple[str, int, dict[int, str]]:
    """流式计算副本在 [start,end) 的拼接哈希，附整段摘要与读量。

    两个 hasher 一次遍历：一个累积回执范围的拼接哈希，另一个逐段重置以
    记录每个完整段的 sha256，供裁决后写回 segment_digests。
    """

    range_hasher = hashlib.sha256()
    read_bytes = 0
    per_segment: dict[int, str] = {}
    fd = fd_for(copy)
    for i in involved:
        seg_start, seg_end = segments[i]
        seg_hasher = hashlib.sha256()
        seg_offset = seg_start
        while seg_offset < seg_end:
            part = os.pread(
                fd, min(chunk_size, seg_end - seg_offset), seg_offset
            )
            if not part:
                break
            seg_hasher.update(part)
            lo = max(start, seg_offset)
            hi = min(end, seg_offset + len(part))
            if hi > lo:
                range_hasher.update(part[lo - seg_offset: hi - seg_offset])
            seg_offset += len(part)
        per_segment[i] = seg_hasher.hexdigest()
        read_bytes += seg_end - seg_start
    return range_hasher.hexdigest(), read_bytes, per_segment


def _apply_receipts(
    *,
    receipt: Receipt,
    segments: list[tuple[int, int]],
    segment_status: dict[int, str],
    segment_digests: dict[int, str],
    segment_provider: dict[int, int],
    claims_by_copy: dict[int, list[BlockClaim]],
    copies: list[CopyInfo],
    conflicts: list[Conflict],
    size: int,
    chunk_size: int,
    fd_for: Callable[[CopyInfo], int],
) -> list[dict[str, Any]]:
    """把回执见证叠加到段裁决上，返回逐条回执检查明细。

    回执是原件范围的权威见证，因此当多份本地副本在同一范围内容不一致时，
    仍逐副本独立读回并与回执比对：匹配的副本据此裁决为正确版本，被否的
    旧版本作为可定位证据保留；只有所有副本都不匹配时才升级为矛盾。
    """

    checks: list[dict[str, Any]] = []
    by_exact_range: dict[tuple[int, int], list[ReceiptRange]] = {}
    for rng in receipt.ranges:
        start = max(0, min(size, rng.start))
        end = max(0, min(size, rng.end))
        if start < end:
            by_exact_range.setdefault((start, end), []).append(
                ReceiptRange(start, end, rng.sha256, rng.source)
            )

    seg_starts = [s for s, _ in segments]
    for (start, end), ranges in sorted(by_exact_range.items()):
        first = bisect_right(seg_starts, start) - 1
        last = bisect_right(seg_starts, end - 1) - 1
        involved = list(range(first, last + 1))
        receipt_digests = {r.sha256 for r in ranges}
        receipt_sources = sorted(
            {r.source or "unsourced" for r in ranges}
        )
        check: dict[str, Any] = {
            "start": start,
            "end": end,
            "sources": receipt_sources,
            "declared_sha256": sorted(receipt_digests),
        }

        if len(receipt_digests) > 1:
            # 两站在同一重叠处报了不同内容：回执自身矛盾，无法裁决
            for i in involved:
                segment_status[i] = STATUS_CONFLICT
                segment_digests.pop(i, None)
                segment_provider.pop(i, None)
            conflicts.append(
                Conflict(
                    start=start,
                    end=end,
                    kind="receipt-vs-receipt",
                    evidence=[
                        {
                            "source": r.source or "unsourced",
                            "sha256": r.sha256,
                            "range": [r.start, r.end],
                        }
                        for r in ranges
                    ],
                    conclusion=(
                        f"待核：站点 {receipt_sources} 对 [{start},{end}) "
                        "出具不同 sha256，需判定权威回执"
                    ),
                )
            )
            check["verdict"] = "contradictory-receipts"
            checks.append(check)
            continue

        declared = next(iter(receipt_digests))
        covering = [
            copy
            for copy in copies
            if _copy_covers(copy, claims_by_copy, segments, involved)
        ]
        if not covering:
            # 该范围在所有副本里都是洞/截断：回执无法凭空补数据
            check["verdict"] = "no-local-evidence"
            checks.append(check)
            continue

        local_results = []
        for copy in covering:
            actual, n_read, per_segment = _range_digest(
                copy, segments, involved, start, end, chunk_size, fd_for
            )
            local_results.append((copy, actual, n_read, per_segment))

        matches = [item for item in local_results if item[1] == declared]
        check["local_sha256"] = [
            {"source": copy.label, "sha256": actual}
            for copy, actual, _n, _seg in local_results
        ]

        if matches:
            winner, _digest, n_read, per_segment = matches[0]
            rejected = [
                {
                    "source": copy.label,
                    "data_file": copy.data_file,
                    "blocksize": copy.blocksize,
                    "sha256": actual,
                }
                for copy, actual, _n, _seg in local_results
                if actual != declared
            ]
            check["verdict"] = "match"
            check["served_by"] = winner.label
            check["read_bytes"] = n_read
            check["rejected_evidence"] = rejected
            for i in involved:
                segment_status[i] = STATUS_VERIFIED
                segment_provider[i] = winner.copy_id
                segment_digests[i] = per_segment[i]
            if rejected:
                # 回执裁决了本地版本冲突：移除该范围内的块级矛盾，
                # 被否版本保留在 rejected_evidence 中可追溯
                conflicts[:] = [
                    conflict
                    for conflict in conflicts
                    if not (
                        conflict.kind == "block-mismatch"
                        and conflict.start >= start
                        and conflict.end <= end
                    )
                ]
        else:
            check["verdict"] = "mismatch"
            for i in involved:
                segment_status[i] = STATUS_CONFLICT
                segment_digests.pop(i, None)
                segment_provider.pop(i, None)
            conflicts.append(
                Conflict(
                    start=start,
                    end=end,
                    kind="receipt-mismatch",
                    evidence=[
                        {
                            "source": "receipt",
                            "stations": receipt_sources,
                            "sha256": declared,
                        },
                        *[
                            {
                                "source": copy.label,
                                "data_file": copy.data_file,
                                "sha256": actual,
                            }
                            for copy, actual, _n, _seg in local_results
                        ],
                    ],
                    conclusion=(
                        f"待核：{len(local_results)} 份副本在 "
                        f"[{start},{end}) 均与回执不符，"
                        "需原件判定是缓存版本漂移还是回执有误"
                    ),
                )
            )
        checks.append(check)
    return checks


def _assembled_digest(
    *,
    segments: list[tuple[int, int]],
    segment_provider: dict[int, int],
    copies: list[CopyInfo],
    chunk_size: int,
    opener: Opener,
) -> str:
    """对裁决后的完整件按段流式读回，计算全长 sha256。"""

    hasher = hashlib.sha256()
    fds: dict[int, int] = {}
    try:
        for index, (start, end) in enumerate(segments):
            provider = copies[segment_provider[index]]
            fd = fds.get(provider.copy_id)
            if fd is None:
                fd = opener(provider.data_file, os.O_RDONLY)
                fds[provider.copy_id] = fd
            stream_digest(fd, start, end, chunk_size, hasher)
        return hasher.hexdigest()
    finally:
        for fd in fds.values():
            os.close(fd)
