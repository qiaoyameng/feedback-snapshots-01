"""Accounting wrappers that measure exactly which bytes are read from files.

The ledger counts *bytes actually returned by read calls*; seeks are free.
This is what the "peak read volume" of an indexing run is measured against.
"""

from __future__ import annotations

import hashlib
import os
from collections import defaultdict
from pathlib import Path


class ReadLedger:
    """Records read activity per file path."""

    def __init__(self) -> None:
        self.bytes_read: dict[str, int] = defaultdict(int)
        self.intervals: dict[str, list[tuple[int, int]]] = defaultdict(list)
        self.open_count: dict[str, int] = defaultdict(int)

    def open(self, path: str | os.PathLike[str]) -> "CountingReader":
        key = str(path)
        self.open_count[key] += 1
        return CountingReader(open(path, "rb"), self, key)

    def record(self, key: str, offset: int, data: bytes) -> None:
        self.bytes_read[key] += len(data)
        self.intervals[key].append((offset, offset + len(data)))

    def total_bytes(self) -> int:
        return sum(self.bytes_read.values())

    def bytes_for(self, path: str | os.PathLike[str]) -> int:
        return self.bytes_read.get(str(path), 0)

    def opens_for(self, path: str | os.PathLike[str]) -> int:
        return self.open_count.get(str(path), 0)

    def bytes_read_beyond(self, path: str | os.PathLike[str], offset: int) -> int:
        """Bytes read at or past ``offset`` (used to prove pixel regions are
        never touched)."""
        return sum(
            end - max(start, offset)
            for start, end in self.intervals.get(str(path), [])
            if end > offset
        )


class CountingReader:
    """File-like wrapper that reports every read to a ledger and keeps a
    digest of exactly the bytes (and offsets) that were read."""

    def __init__(self, raw, ledger: ReadLedger, key: str) -> None:
        self._raw = raw
        self._ledger = ledger
        self._key = key
        self._hasher = hashlib.sha1()

    def read(self, size: int = -1) -> bytes:
        pos = self._raw.tell()
        data = self._raw.read(size)
        if data:
            self._ledger.record(self._key, pos, data)
            self._hasher.update(pos.to_bytes(8, "little"))
            self._hasher.update(data)
        return data

    def read1(self, size: int = -1) -> bytes:
        return self.read(size)

    def readinto(self, buffer) -> int:
        pos = self._raw.tell()
        n = self._raw.readinto(buffer)
        if n:
            data = bytes(buffer[:n])
            self._ledger.record(self._key, pos, data)
            self._hasher.update(pos.to_bytes(8, "little"))
            self._hasher.update(data)
        return n

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        return self._raw.seek(offset, whence)

    def tell(self) -> int:
        return self._raw.tell()

    def close(self) -> None:
        self._raw.close()

    @property
    def closed(self) -> bool:
        return self._raw.closed

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    @property
    def name(self) -> str:
        return self._key

    def hexdigest(self) -> str:
        return self._hasher.hexdigest()

    def __enter__(self) -> "CountingReader":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def __getattr__(self, item):
        return getattr(self._raw, item)


def default_open(path: str | os.PathLike[str]):
    return open(path, "rb")
