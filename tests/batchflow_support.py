"""Shared fixtures and scenario builders for the batchflow acceptance tests.

The page files are genuine old-style BIFF streams (raw BIFF4, which xlrd reads
directly), so the acceptance tests exercise the real ``xlrd`` import path
rather than mocked page objects.
"""

from __future__ import annotations

import json
import random
import struct
from pathlib import Path
from typing import Any

PAGE_COUNT = 40

# Seven cross-page batches whose required original page numbers interleave
# across the whole 1..40 transmission.
INTERLEAVED_BATCHES: list[dict[str, Any]] = [
    {"batch_id": "BATCH-ALPHA", "pages": [1, 8, 15, 22, 29, 36]},
    {"batch_id": "BATCH-BRAVO", "pages": [2, 9, 16, 23, 30, 37]},
    {"batch_id": "BATCH-CHARLIE", "pages": [3, 10, 17, 24, 31, 38], "resend": True},
    {"batch_id": "BATCH-DELTA", "pages": [4, 11, 18, 25, 32, 39]},
    {"batch_id": "BATCH-ECHO", "pages": [5, 12, 19, 26, 33, 40]},
    {"batch_id": "BATCH-FOXTROT", "pages": [6, 13, 20, 27, 34]},
    {"batch_id": "BATCH-GOLF", "pages": [7, 14, 21, 28, 35]},
]


def _record(code: int, payload: bytes) -> bytes:
    return struct.pack("<HH", code, len(payload)) + payload


def write_biff4_xls(path: str | Path, rows: list[list[Any]]) -> Path:
    """Write a minimal but valid raw BIFF4 .xls readable by xlrd."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = _record(0x0409, bytes.fromhex("000010000000"))  # BOF (BIFF4)
    nrows = len(rows)
    ncols = max((len(row) for row in rows), default=0)
    stream += _record(
        0x0200,
        struct.pack("<HHHHH", 0, max(0, nrows - 1), 0, max(0, ncols - 1), 0),
    )  # DIMENSIONS
    stream += _record(0x0042, struct.pack("<H", 1252))  # CODEPAGE
    for rowx, row in enumerate(rows):
        for colx, value in enumerate(row):
            if isinstance(value, str):
                encoded = value.encode("ascii", errors="replace")
                stream += _record(
                    0x0204,
                    struct.pack("<HHH", rowx, colx, 0)
                    + struct.pack("<H", len(encoded))
                    + encoded,
                )  # LABEL
            elif isinstance(value, bool):
                stream += _record(
                    0x0203,
                    struct.pack("<HHH", rowx, colx, 0)
                    + struct.pack("<d", 1.0 if value else 0.0),
                )  # NUMBER
            elif isinstance(value, (int, float)):
                stream += _record(
                    0x0203,
                    struct.pack("<HHH", rowx, colx, 0) + struct.pack("<d", float(value)),
                )  # NUMBER
    stream += _record(0x000A, b"")  # EOF
    path.write_bytes(stream)
    return path


def page_rows(page_no: int) -> list[list[Any]]:
    return [
        ["PAGE_NO", page_no],
        ["WORK_PAGE_ORIGINAL", "WP-%03d" % page_no],
        ["PAGE_CONTENT", "interleaved-page-%02d-payload" % page_no],
        ["SEQUENCE_VALUE", page_no * 7 + 3],
    ]


def write_page_file(inbox: Path, page_no: int, *, filename: str | None = None,
                    rows: list[list[Any]] | None = None) -> Path:
    name = filename or "work_page_%02d.xls" % page_no
    return write_biff4_xls(inbox / name, rows or page_rows(page_no))


def write_manifest(inbox: Path, batches: list[dict[str, Any]] | None = None,
                  name: str = "manifest.json") -> Path:
    manifest = {"schema": "batchflow.manifest/1", "batches": batches or INTERLEAVED_BATCHES}
    path = inbox / name
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def arrival_permutation(page_count: int = PAGE_COUNT, seed: int = 20261211) -> list[int]:
    order = list(range(1, page_count + 1))
    random.Random(seed).shuffle(order)
    return order


def build_interleaved_scenario(root: Path, *, page_count: int = PAGE_COUNT,
                               batches: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    root = Path(root)
    inbox = root / "inbox"
    workdir = root / "work"
    receiver = root / "receiver"
    inbox.mkdir(parents=True, exist_ok=True)
    chosen_batches = batches if batches is not None else [
        batch for batch in INTERLEAVED_BATCHES
        if all(page <= page_count for page in batch["pages"])
    ]
    write_manifest(inbox, chosen_batches)
    for page_no in range(1, page_count + 1):
        write_page_file(inbox, page_no)
    legacy_path = write_biff4_xls(inbox / "normal_single_order.xls", [
        ["ORDER_ID", "WO-2026-0001"],
        ["CUSTOMER", "ACME LEGACY"],
        ["ITEM", "STANDALONE WORK ORDER"],
        ["QTY", 5],
    ])
    return {
        "root": root,
        "inbox": inbox,
        "workdir": workdir,
        "receiver": receiver,
        "batches": chosen_batches,
        "legacy_file": legacy_path,
        "arrival_order": arrival_permutation(page_count),
    }


def build_crash_mix_scenario(root: Path) -> dict[str, Any]:
    root = Path(root)
    inbox = root / "inbox"
    workdir = root / "work"
    receiver = root / "receiver"
    inbox.mkdir(parents=True, exist_ok=True)
    batches = [
        {"batch_id": "B-DOUBT-ACCEPTED", "pages": [1, 2]},
        {"batch_id": "B-DOUBT-LOST", "pages": [3, 4]},
        {"batch_id": "B-UNSENT", "pages": [5, 6]},
    ]
    write_manifest(inbox, batches)
    for page_no in range(1, 7):
        write_page_file(inbox, page_no, rows=[
            ["PAGE_NO", page_no],
            ["PAGE_CONTENT", "crash-mix-page-%d" % page_no],
        ])
    return {
        "root": root,
        "inbox": inbox,
        "workdir": workdir,
        "receiver": receiver,
        "batches": batches,
    }
