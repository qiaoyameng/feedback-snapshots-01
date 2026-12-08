"""把审计结论实体化为离线封存件。

封存件只收录审计通过的范围（``consistent`` / ``verified``），矛盾处与
缺证处一律保留为稀疏洞，绝不写零填充，因此：

- 完整件：所有段均通过、无洞，可直接作为原件离线打开，并附全长 sha256；
- 部分件：只含可继续使用的范围，洞的精确坐标写入封存清单，待后续补证。

数据搬运按块长流式 ``pread`` / ``pwrite`` 进行，并优先使用文件系统克隆
（APFS ``clonefile``、Linux ``FICLONE``），不会把整套缓存复制一遍；额外
内存上界约为块长。
"""

from __future__ import annotations

import ctypes
import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Self

from .audit import (
    DEFAULT_CHUNK_SIZE,
    STATUS_CONSISTENT,
    STATUS_VERIFIED,
    AuditResult,
    _merge_intervals,
    stream_digest,
)

MANIFEST_NAME = "archive-manifest.json"
_FICLONE = 0x40049409  # Linux ioctl number

Opener = Callable[[str, int], int]


def _default_opener(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_RDONLY)


@dataclass
class ArchiveOutcome:
    """封存结果。"""

    path: str
    output_file: str
    complete: bool
    size: int
    written_ranges: list[tuple[int, int]]
    hole_ranges: list[tuple[int, int]]
    whole_file_digest: str | None
    copy_mode: str
    manifest_path: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "output_file": self.output_file,
            "complete": self.complete,
            "size": self.size,
            "whole_file_digest": self.whole_file_digest,
            "copy_mode": self.copy_mode,
            "written_ranges": [list(r) for r in self.written_ranges],
            "hole_ranges": [list(r) for r in self.hole_ranges],
            "manifest_path": self.manifest_path,
        }


def clone_file(src: str, dst: str) -> bool:
    """文件系统级 CoW 克隆，成功返回 True。

    - macOS: ``clonefile(2)``（APFS）；
    - Linux: ``ioctl(FICLONE)``（btrfs/xfs 等）；
    - 不支持、跨文件系统或目标已存在时返回 False，由调用方退回流式复制。
    克隆不复制数据块，多份数百 MiB 缓存也不会产生整套物理副本。
    """

    if os.path.exists(dst):
        return False
    if hasattr(os, "uname") and os.uname().sysname == "Darwin":
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            rc = libc.clonefile(
                src.encode("utf-8"), dst.encode("utf-8"), ctypes.c_uint32(0)
            )
            if rc == 0:
                return True
        except (OSError, AttributeError):
            return False
        return False
    try:
        src_fd = os.open(src, os.O_RDONLY)
        try:
            dst_fd = os.open(dst, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o644)
            try:
                import fcntl

                fcntl.ioctl(dst_fd, _FICLONE, src_fd)
                return True
            except (OSError, AttributeError):
                return False
            finally:
                os.close(dst_fd)
        finally:
            os.close(src_fd)
    except OSError:
        if os.path.exists(dst):
            os.remove(dst)
        return False


def _stream_copy_range(
    src_fd: int,
    dst_fd: int,
    start: int,
    end: int,
    chunk_size: int,
) -> int:
    written = 0
    offset = start
    while offset < end:
        part = os.pread(src_fd, min(chunk_size, end - offset), offset)
        if not part:
            break
        os.pwrite(dst_fd, part, offset)
        written += len(part)
        offset += len(part)
    return written


def materialize_archive(
    result: AuditResult,
    output_dir: str,
    output_name: str | None = None,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    opener: Opener = _default_opener,
    use_clone: bool = True,
) -> ArchiveOutcome:
    """按审计结论生成封存数据文件与清单。

    只实体化通过裁决的段；矛盾/缺证段在输出文件中保持稀疏洞。输出文件
    先 ``ftruncate`` 到全长，因此洞不占磁盘块，也不会出现伪造的零。
    """

    os.makedirs(output_dir, exist_ok=True)
    name = output_name or os.path.basename(result.path.rstrip("/")) or "archive.bin"
    output_file = os.path.join(output_dir, name)

    good_segments = [
        (index, segment)
        for index, segment in enumerate(result.segments)
        if result.segment_status.get(index)
        in (STATUS_CONSISTENT, STATUS_VERIFIED)
    ]
    good_ranges = _merge_intervals([segment for _, segment in good_segments])
    hole_ranges = _merge_intervals(
        [
            segment
            for index, segment in enumerate(result.segments)
            if result.segment_status.get(index)
            not in (STATUS_CONSISTENT, STATUS_VERIFIED)
        ]
    )

    single_source = (
        len({result.segment_provider[index] for index, _ in good_segments}) == 1
        if good_segments
        else False
    )

    copy_mode = "stream"
    if os.path.exists(output_file):
        os.remove(output_file)

    if use_clone and single_source and not hole_ranges:
        # 完整件且全部来自同一副本：整文件 CoW 克隆，不复制数据块
        provider = result.copies[result.segment_provider[good_segments[0][0]]]
        if clone_file(provider.data_file, output_file):
            copy_mode = "clonefile"

    dst_fd = os.open(
        output_file,
        os.O_RDWR
        if copy_mode == "clonefile"
        else os.O_RDWR | os.O_CREAT | os.O_EXCL,
        0o644,
    )
    open_fds: dict[int, int] = {}
    try:
        os.ftruncate(dst_fd, result.size)

        if copy_mode != "clonefile":
            for index, (start, end) in good_segments:
                provider = result.copies[result.segment_provider[index]]
                src_fd = open_fds.get(provider.copy_id)
                if src_fd is None:
                    src_fd = opener(provider.data_file, os.O_RDONLY)
                    open_fds[provider.copy_id] = src_fd
                _stream_copy_range(src_fd, dst_fd, start, end, chunk_size)
        os.fsync(dst_fd)
    finally:
        for fd in open_fds.values():
            os.close(fd)
        os.close(dst_fd)

    digest: str | None = None
    if result.complete:
        fd = opener(output_file, os.O_RDONLY)
        try:
            digest, _ = stream_digest(fd, 0, result.size, chunk_size)
        finally:
            os.close(fd)
        if (
            result.whole_file_digest is not None
            and digest != result.whole_file_digest
        ):
            raise RuntimeError(
                "封存件全长哈希与审计裁决不一致，封存中止: "
                f"{digest} != {result.whole_file_digest}"
            )

    manifest = {
        "format": "offline-archive-1",
        "path": result.path,
        "data_file": os.path.basename(output_file),
        "size": result.size,
        "complete": result.complete,
        "whole_file_digest": digest,
        "audit_digest": result.whole_file_digest,
        "copy_mode": copy_mode,
        "written_ranges": [list(r) for r in good_ranges],
        "hole_ranges": [list(r) for r in hole_ranges],
        "conflicts": [c.to_dict() for c in result.conflicts],
        "missing": [list(r) for r in result.missing],
        "receipt_checks": result.receipt_checks,
        "segments": [
            {
                "start": start,
                "end": end,
                "status": result.segment_status[index],
                "sha256": result.segment_digests.get(index),
                "provider": result.copies[
                    result.segment_provider[index]
                ].label
                if index in result.segment_provider
                else None,
            }
            for index, (start, end) in enumerate(result.segments)
        ],
    }
    manifest_path = os.path.join(output_dir, MANIFEST_NAME)
    with open(manifest_path, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2, ensure_ascii=False)

    return ArchiveOutcome(
        path=result.path,
        output_file=output_file,
        complete=result.complete,
        size=result.size,
        written_ranges=good_ranges,
        hole_ranges=hole_ranges,
        whole_file_digest=digest,
        copy_mode=copy_mode,
        manifest_path=manifest_path,
    )


class OfflineArchiveReader:
    """封存件的离线只读入口。

    不依赖任何原始缓存目录或网络：直接读取封存数据文件，读洞时抛出
    :class:`MissingRangeError` 而不是静默返回零，避免把未见证区域误用。
    """

    def __init__(self, archive_dir: str):
        manifest_path = os.path.join(archive_dir, MANIFEST_NAME)
        with open(manifest_path, encoding="utf-8") as handle:
            self.manifest = json.load(handle)
        data_name = os.path.basename(
            self.manifest.get("data_file")
            or os.path.join(archive_dir, os.path.basename(self.manifest["path"]))
        )
        self.data_file = os.path.join(archive_dir, data_name)
        if not os.path.exists(self.data_file):
            raise FileNotFoundError(self.data_file)
        self.size = int(self.manifest["size"])
        self._written = sorted(
            (int(a), int(b)) for a, b in self.manifest["written_ranges"]
        )
        self._closed = False
        self._fd = os.open(self.data_file, os.O_RDONLY)

    def close(self) -> None:
        if not self._closed:
            os.close(self._fd)
            self._closed = True

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _ensure_covered(self, start: int, end: int) -> None:
        cursor = start
        for range_start, range_end in self._written:
            if range_end <= cursor:
                continue
            if range_start > cursor:
                break
            cursor = max(cursor, range_end)
            if cursor >= end:
                return
        raise MissingRangeError(
            f"[{start},{end}) 落入封存件缺证/矛盾洞范围，"
            f"洞坐标见 {MANIFEST_NAME} 的 hole_ranges"
        )

    def read(self, start: int, end: int) -> bytes:
        start = max(0, start)
        end = min(self.size, end)
        if start >= end:
            return b""
        self._ensure_covered(start, end)
        return os.pread(self._fd, end - start, start)

    def verify_digest(self, chunk_size: int = DEFAULT_CHUNK_SIZE) -> str | None:
        """完整件复核全长 sha256；部分件返回 None。"""

        if not self.manifest.get("complete"):
            return None
        digest, _ = stream_digest(self._fd, 0, self.size, chunk_size)
        expected = self.manifest.get("whole_file_digest")
        if expected and digest != expected:
            raise RuntimeError(
                f"封存件哈希不符: {digest} != {expected}"
            )
        return digest


class MissingRangeError(RuntimeError):
    """读取范围落入封存件的缺证/矛盾洞。"""


def hash_file(
    path: str,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    opener: Opener = _default_opener,
) -> str:
    """工具函数：流式计算任意本地文件的 sha256。"""

    fd = opener(path, os.O_RDONLY)
    try:
        size = os.fstat(fd).st_size
        digest, _ = stream_digest(fd, 0, size, chunk_size)
    finally:
        os.close(fd)
    return digest
