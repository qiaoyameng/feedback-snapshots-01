"""Append-only MessagePack row store with row-level random access.

Every row is one MessagePack object written back to back.  The store records
the byte offset of every row so that incremental readers can seek directly to
the rows they need instead of re-scanning the whole file.  Every byte range
that is actually read is logged in ``read_log`` so acceptance tests can
observe which row positions MessagePack really touched.
"""

from __future__ import annotations

import os
from typing import Any, Iterator

import msgpack


class RowStore:
    """An append-only log of MessagePack rows with offset-indexed reads."""

    def __init__(self, path: str):
        self.path = path
        self.offsets: list[int] = []
        # (offset, length) of every byte range actually read from disk.
        self.read_log: list[tuple[int, int]] = []
        if os.path.exists(path):
            self._index_existing()

    def _index_existing(self) -> None:
        with open(self.path, "rb") as f:
            unpacker = msgpack.Unpacker(f, raw=False)
            offset = 0
            for _ in unpacker:
                self.offsets.append(offset)
                offset = unpacker.tell()

    def __len__(self) -> int:
        return len(self.offsets)

    def append(self, row: Any) -> int:
        """Append one row, return its row number."""
        data = msgpack.packb(row, use_bin_type=True)
        row_no = len(self.offsets)
        with open(self.path, "ab") as f:
            self.offsets.append(f.tell())
            f.write(data)
        return row_no

    def extend(self, rows: list[Any]) -> list[int]:
        return [self.append(row) for row in rows]

    def iter_rows(self) -> Iterator[tuple[int, Any]]:
        """Sequentially yield (row_number, row); logs one read range."""
        if not os.path.exists(self.path):
            return
        with open(self.path, "rb") as f:
            start = f.tell()
            unpacker = msgpack.Unpacker(f, raw=False)
            for row_no, row in enumerate(unpacker):
                yield row_no, row
            self.read_log.append((start, f.tell() - start))

    def read_rows_at(self, row_numbers: list[int]) -> list[Any]:
        """Read only the given rows, seeking to each recorded offset."""
        if not row_numbers:
            return []
        size = os.path.getsize(self.path)
        rows = []
        with open(self.path, "rb") as f:
            for row_no in row_numbers:
                offset = self.offsets[row_no]
                end = self.offsets[row_no + 1] if row_no + 1 < len(self.offsets) else size
                f.seek(offset)
                rows.append(msgpack.unpackb(f.read(end - offset), raw=False))
                self.read_log.append((offset, end - offset))
        return rows

    def reset_read_log(self) -> None:
        self.read_log.clear()
