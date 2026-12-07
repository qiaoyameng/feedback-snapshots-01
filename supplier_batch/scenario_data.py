"""Canonical scenario data for GSB1109-PERSONAL-62849.

The same data is used by the pytest acceptance narrative, the in-process CLI
demo and the real subprocess crash/restart example, so all three exercise the
identical story:

* v1 blocks A, B, C: A succeeds; B commits but the outer layer loses the ack;
  C contains a value ("面议") that strict conversion cannot handle.
* After restart the same path holds v2: A has identical content digest, B has
  different content (and a stale retransmission of old B arrives first), C is
  corrected to a numeric price.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .bundle import digest_content, write_bundle

FILE_ID = "SUP-GSB1109-62849"
PATH_BASENAME = "supplier_import.json"

# v1 / block A - identical content in v2, so v2/A is reused from v1/A.
A_ROWS: list[dict[str, Any]] = [
    {"sku": "A-001", "name": "内六角螺钉 M6×20", "price": "0.12", "qty": "1000"},
    {"sku": "A-002", "name": "平垫圈 Φ6", "price": "0.03", "qty": "2000"},
]

# v1 / block B - committed exactly once before the ack was lost; its content
# differs from v2/B and must never satisfy the v2/B slot.
B_V1_ROWS: list[dict[str, Any]] = [
    {"sku": "B-001", "name": "伺服电机（旧款）", "price": "1280.00", "qty": "2"},
    {"sku": "B-002", "name": "驱动器（旧款）", "price": "960.50", "qty": "1"},
]

# v1 / block C - one row carries an unconvertible price; the whole block stays
# in the pending queue with the original value preserved.
C_V1_BAD_ROWS: list[dict[str, Any]] = [
    {"sku": "C-001", "name": "温度传感器", "price": "45.00", "qty": "10"},
    {"sku": "C-002", "name": "定制线束", "price": "面议", "qty": "4"},
]

# A healthy v1 C used by the publish-pointer retention test.
C_V1_GOOD_ROWS: list[dict[str, Any]] = [
    {"sku": "C-001", "name": "温度传感器", "price": "45.00", "qty": "10"},
    {"sku": "C-002", "name": "定制线束", "price": "120.00", "qty": "4"},
]

# v2 / block B - genuinely new content: changed names/prices plus a new SKU.
B_V2_ROWS: list[dict[str, Any]] = [
    {"sku": "B-001", "name": "伺服电机（新款）", "price": "1399.00", "qty": "2"},
    {"sku": "B-002", "name": "驱动器（新款）", "price": "1024.00", "qty": "1"},
    {"sku": "B-003", "name": "增量编码器", "price": "320.00", "qty": "1"},
]

# v2 / block C - the previously unconvertible value is corrected.
C_V2_ROWS: list[dict[str, Any]] = [
    {"sku": "C-001", "name": "温度传感器", "price": "46.00", "qty": "12"},
    {"sku": "C-002", "name": "定制线束", "price": "188.00", "qty": "4"},
]

V1_BLOCKS_BAD_C: dict[str, list[dict[str, Any]]] = {
    "A": A_ROWS,
    "B": B_V1_ROWS,
    "C": C_V1_BAD_ROWS,
}

V1_BLOCKS_GOOD_C: dict[str, list[dict[str, Any]]] = {
    "A": A_ROWS,
    "B": B_V1_ROWS,
    "C": C_V1_GOOD_ROWS,
}

V2_BLOCKS: dict[str, list[dict[str, Any]]] = {
    "A": A_ROWS,
    "B": B_V2_ROWS,
    "C": C_V2_ROWS,
}


def digest_of(rows: list[dict[str, Any]]) -> str:
    return digest_content(rows)


DIGEST_A = digest_of(A_ROWS)
DIGEST_B_V1 = digest_of(B_V1_ROWS)
DIGEST_C_V1_BAD = digest_of(C_V1_BAD_ROWS)
DIGEST_B_V2 = digest_of(B_V2_ROWS)
DIGEST_C_V2 = digest_of(C_V2_ROWS)


def write_v1_bundle(path: str | Path, *, bad_c: bool = True) -> Path:
    blocks = V1_BLOCKS_BAD_C if bad_c else V1_BLOCKS_GOOD_C
    return write_bundle(path, FILE_ID, "v1", blocks)


def write_v2_bundle(path: str | Path) -> Path:
    return write_bundle(path, FILE_ID, "v2", V2_BLOCKS)
