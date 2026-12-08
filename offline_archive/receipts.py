"""范围回执（receipt）。

回执是离线机器之外出具的、对原件某些字节范围的内容见证。每条记录给出
``[start, end)`` 偏移区间与该区间的 sha256，可选标注来源站点。核验时
只把实际副本在同一区间的读回与回执比对：

- 哈希一致 => 该范围得到见证（verified）；
- 哈希不一致 => 该范围与回执矛盾（conflict），保留可定位的原件与待核结论；
- 没有任何回执覆盖 => 不在见证范围内，不能据此判真伪。

文件格式为 JSON 列表，UTF-8，例如::

    [
      {
        "path": "data/part-000.bin",
        "ranges": [
          {"start": 0, "end": 4096, "sha256": "..."},
          {"start": 8192, "end": 12288, "sha256": "...", "source": "station-b"}
        ]
      }
    ]

同一路径可以由多份回执、多个站点共同见证；同一范围出现不同 sha256 时
由核验方登记为站点间矛盾，而不是在加载阶段静默覆盖。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ReceiptRange:
    """一条字节范围见证。"""

    start: int
    end: int
    sha256: str
    source: str = ""

    def __post_init__(self) -> None:
        if self.start < 0 or self.end <= self.start:
            raise ValueError(
                f"回执范围必须满足 0 <= start < end，得到 [{self.start}, {self.end})"
            )
        if len(self.sha256) != 64:
            raise ValueError(f"回执 sha256 应为 64 位十六进制，得到 {self.sha256!r}")
        int(self.sha256, 16)

    @property
    def length(self) -> int:
        return self.end - self.start

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "start": self.start,
            "end": self.end,
            "sha256": self.sha256,
        }
        if self.source:
            out["source"] = self.source
        return out


@dataclass
class Receipt:
    """单个原件路径的全部范围见证。"""

    path: str
    ranges: list[ReceiptRange] = field(default_factory=list)

    def normalized(self) -> Receipt:
        """返回按偏移排序的新回执。

        重叠范围（含同范围不同 sha256 的站点异见）全部保留：它们正是审计
        阶段需要定位的矛盾证据，不能在加载时静默合并或丢弃。
        """

        ordered = sorted(self.ranges, key=lambda r: (r.start, r.end))
        return Receipt(path=self.path, ranges=ordered)


def _coerce_entry(entry: dict[str, Any]) -> Receipt:
    if not isinstance(entry, dict) or "path" not in entry:
        raise ValueError("回执每条记录必须包含 path 字段")
    path = os.fspath(entry["path"])
    raw_ranges = entry.get("ranges")
    if not isinstance(raw_ranges, list) or not raw_ranges:
        raise ValueError(f"回执 {path} 必须包含非空 ranges 列表")
    ranges = [
        ReceiptRange(
            start=int(r["start"]),
            end=int(r["end"]),
            sha256=str(r["sha256"]).lower(),
            source=str(r.get("source", "")),
        )
        for r in raw_ranges
    ]
    return Receipt(path=path, ranges=ranges).normalized()


def load_receipts(*paths: str) -> dict[str, Receipt]:
    """加载一份或多份回执 JSON，按原件路径合并。

    不同回执对同一路径给出的范围都会保留；完全相同的范围若 sha256 不同，
    在合并结果中同样保留，由审计阶段判定为站点间矛盾。
    """

    combined: dict[str, Receipt] = {}
    for receipt_path in paths:
        with open(receipt_path, encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, list):
            raise ValueError(f"回执文件 {receipt_path} 顶层必须是 JSON 列表")
        for entry in payload:
            receipt = _coerce_entry(entry)
            existing = combined.get(receipt.path)
            if existing is None:
                combined[receipt.path] = receipt
            else:
                existing.ranges = Receipt(
                    path=receipt.path, ranges=existing.ranges + receipt.ranges
                ).normalized().ranges
    return combined
