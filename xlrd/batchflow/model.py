"""Auditable batch collection and delivery for split old-Excel work pages.

The package sits next to the classic :mod:`xlrd` import path.  It turns an
intake directory described by a stable batch manifest into exactly-once,
checkpointed deliveries backed by a real file-based receiving station with
persistent batch receipts.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_CHECKPOINT = "batchflow.checkpoint/1"
SCHEMA_MANIFEST = "batchflow.manifest/1"
SCHEMA_DELIVERY_LIST = "batchflow.delivery-list/1"
SCHEMA_BUNDLE = "batchflow.batch-bundle/1"
SCHEMA_RECEIPT = "batchflow.receipt/1"

STATE_WAITING = "waiting"
STATE_COMPLETE = "complete"
STATE_DISPATCHING = "dispatching"
STATE_DELIVERED = "delivered"

ALL_STATES = (
    STATE_WAITING,
    STATE_COMPLETE,
    STATE_DISPATCHING,
    STATE_DELIVERED,
)

RESIDENT_LIMIT_DEFAULT = 3


class BatchFlowError(Exception):
    """Base class for batch-flow errors."""


class ManifestError(BatchFlowError):
    """The batch manifest is missing or malformed."""


class PageIdentityError(BatchFlowError):
    """A transmitted page cannot be tied to an original work-page number."""


class CrashSimulated(BatchFlowError):
    """Raised by a fault hook to emulate a process death at a checkpoint."""

    def __init__(self, point: str, context: dict[str, Any] | None = None):
        self.point = point
        self.context = context or {}
        super().__init__("Simulated crash at checkpoint point %r" % point)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return "%s-%s" % (prefix, uuid.uuid4().hex[:12])


def sha256_bytes(data: bytes) -> str:
    return "sha256:%s" % hashlib.sha256(data).hexdigest()


def sha256_file(path: str | Any) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return "sha256:%s" % digest.hexdigest()


def safe_name(value: Any, fallback: str = "item") -> str:
    text = str(value if value is not None else "").strip()
    text = re.sub(r"[^A-Za-z0-9._\-]+", "_", text)
    text = text.strip("._-")
    return text or fallback


_PAGE_WRAPPER_RE = re.compile(
    r"^(?:第?\s*(?:工作页|页|工作表|sheet|page|p)"
    r"[\s_\-:：]*)?0*(\d+)(?:\s*(?:页|工作页|工作表|sheet|page))?$",
    re.IGNORECASE,
)
_DIGIT_RUN_RE = re.compile(r"(\d+)")


def page_key(value: Any) -> str:
    """Return the stable matching key for an original work-page number.

    Numeric originals ``7``, ``"07"`` and ``"7.0"`` all share key ``"7"``.
    Label-style originals such as ``"A1"`` keep their folded form so they do
    not collide with plain numeric page one.
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else repr(value)
    text = str(value).strip()
    if not text:
        return ""
    if re.fullmatch(r"[+-]?\d+", text):
        return str(int(text))
    if re.fullmatch(r"[+-]?\d+\.0+", text):
        return str(int(float(text)))
    match = _PAGE_WRAPPER_RE.match(text)
    if match:
        return str(int(match.group(1)))
    digits = _DIGIT_RUN_RE.findall(text)
    if len(digits) == 1:
        core = text.replace(digits[0], "", 1)
        if re.fullmatch(r"[\s_\-\.:：#第页工作表工作页]*", core):
            return str(int(digits[0]))
    return text.casefold()


def parse_bool_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if value is None:
        return False
    text = str(value).strip().lower()
    return text in {
        "1", "true", "t", "yes", "y", "on", "retransmit", "resend",
        "是", "重送", "重送标识", "重发",
    }


@dataclasses.dataclass
class BatchSpec:
    """A batch declared by the intake directory manifest."""

    batch_id: str
    pages: list[Any]
    resend: bool = False
    title: str | None = None
    source: str | None = None
    raw: dict[str, Any] = dataclasses.field(default_factory=dict)

    @property
    def page_keys(self) -> list[str]:
        return [page_key(page) for page in self.pages]

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "pages": list(self.pages),
            "page_keys": self.page_keys,
            "resend": self.resend,
            "title": self.title,
            "source": self.source,
            "raw": self.raw,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BatchSpec":
        return cls(
            batch_id=str(data["batch_id"]),
            pages=list(data.get("pages", [])),
            resend=parse_bool_flag(data.get("resend", False)),
            title=data.get("title"),
            source=data.get("source"),
            raw=dict(data.get("raw", {})),
        )


@dataclasses.dataclass
class PageData:
    """One fully received and parsed complete work page."""

    page_no: Any
    page_key: str
    source_name: str
    sha256: str
    size: int
    rows: list[list[Any]]
    nrows: int
    ncols: int
    identity_source: str
    arrived_at: str
    sheet_names: list[str] = dataclasses.field(default_factory=list)
    source_path: str | None = None
    origin_artifact: str | None = None
    title: str | None = None
    extras: dict[str, Any] = dataclasses.field(default_factory=dict)

    def to_dict(self, *, include_rows: bool = True) -> dict[str, Any]:
        data = dataclasses.asdict(self)
        if not include_rows:
            data.pop("rows", None)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PageData":
        return cls(
            page_no=data.get("page_no"),
            page_key=str(data["page_key"]),
            source_name=str(data.get("source_name", "")),
            sha256=str(data.get("sha256", "")),
            size=int(data.get("size", 0)),
            rows=list(data.get("rows", [])),
            nrows=int(data.get("nrows", 0)),
            ncols=int(data.get("ncols", 0)),
            identity_source=str(data.get("identity_source", "unknown")),
            arrived_at=str(data.get("arrived_at", "")),
            sheet_names=list(data.get("sheet_names", [])),
            source_path=data.get("source_path"),
            origin_artifact=data.get("origin_artifact"),
            title=data.get("title"),
            extras=dict(data.get("extras", {})),
        )


@dataclasses.dataclass
class Receipt:
    """Persistent acceptance proof written by the downstream station."""

    batch_id: str
    receipt_id: str
    digest: str
    page_count: int
    accepted_at: str
    package_path: str | None = None
    dispatch_id: str | None = None
    duplicate: bool = False
    resend: bool = False

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Receipt":
        return cls(
            batch_id=str(data["batch_id"]),
            receipt_id=str(data.get("receipt_id", "")),
            digest=str(data.get("digest", "")),
            page_count=int(data.get("page_count", 0)),
            accepted_at=str(data.get("accepted_at", "")),
            package_path=data.get("package_path"),
            dispatch_id=data.get("dispatch_id"),
            duplicate=bool(data.get("duplicate", False)),
            resend=bool(data.get("resend", False)),
        )


@dataclasses.dataclass
class IngestResult:
    kind: str
    source: str
    page_key: str | None = None
    page_no: Any = None
    batches: list[str] = dataclasses.field(default_factory=list)
    legacy_order_id: str | None = None
    duplicate: bool = False
    delivered: list[str] = dataclasses.field(default_factory=list)
    detail: dict[str, Any] = dataclasses.field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass
class RecoveryReport:
    adopted: list[str] = dataclasses.field(default_factory=list)
    resent: list[str] = dataclasses.field(default_factory=list)
    delivered: list[str] = dataclasses.field(default_factory=list)
    already_delivered: list[str] = dataclasses.field(default_factory=list)
    listing_repaired: list[str] = dataclasses.field(default_factory=list)
    in_doubt_no_receipt: list[str] = dataclasses.field(default_factory=list)
    missing_receipt: list[str] = dataclasses.field(default_factory=list)
    still_waiting: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    unknown_receipts: list[str] = dataclasses.field(default_factory=list)
    pages_recovered: list[str] = dataclasses.field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @property
    def changed(self) -> bool:
        return bool(
            self.adopted or self.resent or self.delivered or self.listing_repaired
            or self.missing_receipt or self.pages_recovered
        )

    def summary_lines(self) -> list[str]:
        lines = [
            "adopted-from-receipt: %s" % (", ".join(self.adopted) or "-"),
            "resent-after-missing-receipt: %s" % (", ".join(self.resent) or "-"),
            "delivered-complete: %s" % (", ".join(self.delivered) or "-"),
            "already-delivered: %s" % (", ".join(self.already_delivered) or "-"),
            "listing-repaired: %s" % (", ".join(self.listing_repaired) or "-"),
            "still-waiting: %d batch(es)" % len(self.still_waiting),
        ]
        for item in self.still_waiting:
            missing = ", ".join(str(page.get("page_no")) for page in item.get("missing", []))
            lines.append("  - %s missing pages: %s" % (item["batch_id"], missing or "?"))
        return lines


def atomic_write_bytes(path: str | Path, data: bytes) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(".%s.tmp-%s" % (target.name, uuid.uuid4().hex[:8]))
    with open(tmp, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, target)


def atomic_write_json(path: str | Path, payload: Any) -> None:
    atomic_write_bytes(path, (json_dumps(payload) + "\n").encode("utf-8"))


def json_dumps(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False)


def read_json(path: str | Path, default: Any = None) -> Any:
    target = Path(path)
    if not target.exists():
        return default
    with open(target, "r", encoding="utf-8") as handle:
        return json.load(handle)


def append_jsonl(path: str | Path, record: dict[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def read_jsonl(path: str | Path) -> list[dict[str, Any]]:
    target = Path(path)
    if not target.exists():
        return []
    records: list[dict[str, Any]] = []
    with open(target, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    return records
