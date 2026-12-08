import hashlib
import json
import os

import pytest

from offline_archive.audit import DEFAULT_CHUNK_SIZE


@pytest.fixture
def chunk_size():
    # 测试统一用小块，验证内存上界与文件大小无关
    return 1024 * 1024


@pytest.fixture
def default_chunk():
    return DEFAULT_CHUNK_SIZE


class ReadTracker:
    """记录 pread 调用：最大单次长度、总读量、访问区间。

    通过 monkeypatch 替换 ``os.pread``，审计与封存两条路径都会被计量。
    """

    def __init__(self):
        self.max_pread = 0
        self.total_read = 0
        self.call_count = 0
        self.ranges: list[tuple[int, int]] = []

    def install(self, monkeypatch):
        real_pread = os.pread

        def tracked(fd, length, offset):
            part = real_pread(fd, length, offset)
            self.max_pread = max(self.max_pread, length)
            self.total_read += len(part)
            self.call_count += 1
            self.ranges.append((offset, offset + len(part)))
            return part

        monkeypatch.setattr(os, "pread", tracked)
        return self


class WriteTracker:
    """记录 pwrite 调用，证明封存只在通过裁决的区间实写、从不填洞。"""

    def __init__(self):
        self.max_pwrite = 0
        self.total_written = 0
        self.ranges: list[tuple[int, int]] = []

    def install(self, monkeypatch):
        real_pwrite = os.pwrite

        def tracked(fd, data, offset):
            self.max_pwrite = max(self.max_pwrite, len(data))
            self.total_written += len(data)
            self.ranges.append((offset, offset + len(data)))
            return real_pwrite(fd, data, offset)

        monkeypatch.setattr(os, "pwrite", tracked)
        return self


@pytest.fixture
def read_tracker(monkeypatch):
    return ReadTracker().install(monkeypatch)


@pytest.fixture
def write_tracker(monkeypatch):
    return WriteTracker().install(monkeypatch)


def write_sparse(path, size, fills, truncate_to=None):
    """造稀疏文件：ftruncate 到 size，再在 fills={(offset, data)} 处实写。"""

    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        os.ftruncate(fd, size)
        for offset, data in sorted(fills.items()):
            os.pwrite(fd, data, offset)
        if truncate_to is not None:
            os.ftruncate(fd, truncate_to)
        os.fsync(fd)
    finally:
        os.close(fd)
    return path


def version_bytes(pattern, size):
    """某版本的全长真相字节流，与块宽无关。"""

    out = bytearray()
    counter = 0
    while len(out) < size:
        out.extend(
            hashlib.sha256(f"{pattern}|{counter}".encode()).digest()
        )
        counter += 1
    return bytes(out[:size])


def write_block_cache(
    storage,
    fn,
    size,
    blocksize,
    blocks,
    pattern,
    logical_path="data/part.bin",
):
    """仿 fsspec blockcache 布局：稀疏数据文件 + cache JSON 元数据。"""

    truth = version_bytes(pattern, size)
    os.makedirs(storage, exist_ok=True)
    data_file = os.path.join(storage, fn)
    fd = os.open(data_file, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        os.ftruncate(fd, size)
        for block_number in blocks:
            start = block_number * blocksize
            end = min(start + blocksize, size)
            os.pwrite(fd, truth[start:end], start)
        os.fsync(fd)
    finally:
        os.close(fd)

    detail = {
        "original": logical_path,
        "fn": fn,
        "blocks": sorted(blocks),
        "time": 0,
        "uid": f"uid-{pattern}",
        "blocksize": blocksize,
        "size": size,
    }
    meta = os.path.join(storage, "cache")
    payload = {}
    if os.path.exists(meta):
        with open(meta, encoding="utf-8") as handle:
            payload = json.load(handle)
    payload[logical_path] = detail
    with open(meta, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
    return data_file


def write_whole_cache(storage, fn, content, pattern="whole",
                      logical_path="data/part.bin"):
    """仿 filecache/simplecache 整件副本（带元数据）。"""

    os.makedirs(storage, exist_ok=True)
    data_file = os.path.join(storage, fn)
    with open(data_file, "wb") as handle:
        handle.write(content)
    detail = {
        "original": logical_path,
        "fn": fn,
        "blocks": True,
        "time": 0,
        "uid": f"uid-{pattern}",
        "size": len(content),
    }
    meta = os.path.join(storage, "cache")
    payload = {}
    if os.path.exists(meta):
        with open(meta, encoding="utf-8") as handle:
            payload = json.load(handle)
    payload[logical_path] = detail
    with open(meta, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
    return data_file


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_range(data, start, end):
    return sha256_bytes(data[start:end])
