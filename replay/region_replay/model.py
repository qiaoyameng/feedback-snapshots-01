"""Core data model for the GSB1109-PERSONAL-62813 offline region replay."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any

RECORD_ID_RE = re.compile(r"^([A-Za-z]+)-(\d+)$")


def record_sha256(record_id: str, title: str, body: str) -> str:
    payload = json.dumps(
        {"id": record_id, "title": title, "body": body},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def split_record_id(record_id: str) -> tuple[str, int, int]:
    match = RECORD_ID_RE.match(record_id)
    if match is None:
        raise ValueError(f"unsupported record id: {record_id!r}")
    numeric = match.group(2)
    return match.group(1), int(numeric), len(numeric)


def format_record_id(prefix: str, number: int, width: int) -> str:
    return f"{prefix}-{number:0{width}d}"


def id_range(start: str, end: str) -> list[str]:
    start_prefix, start_num, width = split_record_id(start)
    end_prefix, end_num, end_width = split_record_id(end)
    if start_prefix != end_prefix or width != end_width:
        raise ValueError(f"range prefix/width mismatch: {start!r}..{end!r}")
    if end_num < start_num:
        raise ValueError(f"reversed range: {start!r}..{end!r}")
    return [format_record_id(start_prefix, number, width) for number in range(start_num, end_num + 1)]


def range_label(start: str, end: str) -> str:
    return f"{start}..{end}"


@dataclass(frozen=True)
class RegionDecl:
    catalog: str
    region: str
    position: int
    link_text: str
    href: str
    range_start: str
    range_end: str
    pages: int
    page_size: int

    def all_ids(self) -> list[str]:
        return id_range(self.range_start, self.range_end)

    def page_ids(self, page: int) -> list[str]:
        all_ids = self.all_ids()
        begin = (page - 1) * self.page_size
        chunk = all_ids[begin : begin + self.page_size]
        if not chunk:
            raise ValueError(f"page {page} is outside {self.region} ({self.pages} pages)")
        return chunk


@dataclass(frozen=True)
class IndexDoc:
    catalog: str
    source_url: str
    title: str
    regions: list[RegionDecl]


@dataclass(frozen=True)
class RecordRow:
    record_id: str
    title: str
    body: str
    sha256: str


@dataclass(frozen=True)
class PageDoc:
    url: str
    catalog: str | None
    region: str | None
    page: int | None
    total_pages: int | None
    rows: list[RecordRow]


@dataclass(frozen=True)
class Receipt:
    receipt_id: str
    catalog: str
    region: str
    page: int
    url: str
    record_ids: list[str]
    fetched_at: str
    note: str = ""
    arrival: str = "normal"

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "catalog": self.catalog,
            "region": self.region,
            "page": self.page,
            "url": self.url,
            "record_ids": list(self.record_ids),
            "fetched_at": self.fetched_at,
            "note": self.note,
            "arrival": self.arrival,
        }


@dataclass(frozen=True)
class Task:
    task_id: str
    catalog: str
    region: str
    page: int
    total_pages: int
    url: str
    expected_ids: list[str]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "catalog": self.catalog,
            "region": self.region,
            "page": self.page,
            "total_pages": self.total_pages,
            "url": self.url,
            "expected_range": range_label(self.expected_ids[0], self.expected_ids[-1]),
            "expected_ids": list(self.expected_ids),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class Decision:
    catalog: str
    region: str
    page: int
    url: str
    expected_ids: list[str]
    status: str
    evidence: str
    task_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "catalog": self.catalog,
            "region": self.region,
            "page": self.page,
            "url": self.url,
            "expected_range": range_label(self.expected_ids[0], self.expected_ids[-1]),
            "status": self.status,
            "evidence": self.evidence,
            "task_id": self.task_id,
        }


@dataclass
class Ledger:
    replay_now: str
    records: dict[str, dict[str, str]]
    receipts: list[Receipt] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Ledger":
        receipts = [
            Receipt(
                receipt_id=item["receipt_id"],
                catalog=item["catalog"],
                region=item["region"],
                page=int(item["page"]),
                url=item["url"],
                record_ids=list(item["record_ids"]),
                fetched_at=item["fetched_at"],
                note=item.get("note", ""),
                arrival=item.get("arrival", "normal"),
            )
            for item in data.get("receipts", [])
        ]
        records = {
            record_id: dict(record)
            for record_id, record in data.get("warehouse", {}).items()
        }
        return cls(replay_now=data.get("replay_now", ""), records=records, receipts=receipts)

    def receipt(self, receipt_id: str) -> Receipt | None:
        for receipt in self.receipts:
            if receipt.receipt_id == receipt_id:
                return receipt
        return None

    def direct_receipt(self, catalog: str, region: str, page: int) -> Receipt | None:
        for receipt in self.receipts:
            if receipt.catalog == catalog and receipt.region == region and receipt.page == page:
                return receipt
        return None

    def receipts_containing(self, record_ids: list[str]) -> list[tuple[Receipt, list[str]]]:
        wanted = set(record_ids)
        matches: list[tuple[Receipt, list[str]]] = []
        for receipt in self.receipts:
            held = [rid for rid in receipt.record_ids if rid in wanted]
            if held:
                matches.append((receipt, held))
        return matches

    def has_record(self, record_id: str) -> bool:
        return record_id in self.records

    def add_records(self, rows: list[RecordRow]) -> int:
        created = 0
        for row in rows:
            if row.record_id not in self.records:
                self.records[row.record_id] = {
                    "record_id": row.record_id,
                    "title": row.title,
                    "body": row.body,
                    "sha256": row.sha256,
                }
                created += 1
            elif self.records[row.record_id].get("sha256") != row.sha256:
                raise ValueError(f"content hash conflict for {row.record_id}")
        return created

    def add_receipt(self, receipt: Receipt) -> bool:
        if self.receipt(receipt.receipt_id) is not None:
            return False
        self.receipts.append(receipt)
        return True

    def to_state_dict(self) -> dict[str, Any]:
        return {
            "scenario": "GSB1109-PERSONAL-62813 offline replay checkpoint",
            "replay_now": self.replay_now,
            "warehouse": dict(sorted(self.records.items())),
            "receipts": [receipt.to_dict() for receipt in self.receipts],
        }
