"""Domain objects for reconciling published sheets against TXT errata.

The module deliberately keeps money in :class:`decimal.Decimal` and cell
addresses in 1-based A1 notation.  Everything that reaches a report can be
round-tripped through JSON without losing those distinctions.
"""

from __future__ import annotations

import dataclasses
import datetime as _dt
import hashlib
import hmac
import json
import re
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

_CELL_RE = re.compile(r"^([A-Za-z]+)([0-9]+)$")


class ReconError(ValueError):
    """Raised when an input cannot be interpreted safely."""


def utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def col_to_index(col: str) -> int:
    """Convert an Excel column name (``A``, ``AA``) to a zero-based index."""
    col = "".join(ch for ch in str(col).strip().upper() if ch.isalpha())
    if not col:
        raise ReconError("empty column name")
    value = 0
    for ch in col:
        if not ("A" <= ch <= "Z"):
            raise ReconError("invalid column name %r" % (col,))
        value = value * 26 + (ord(ch) - ord("A") + 1)
    return value - 1


def index_to_col(index: int) -> str:
    if index < 0:
        raise ReconError("column index must be >= 0")
    label = ""
    value = index + 1
    while value:
        value, remainder = divmod(value - 1, 26)
        label = chr(ord("A") + remainder) + label
    return label


def parse_cell(address: str) -> Tuple[int, int]:
    """Return ``(row, col)`` zero-based for a 1-based A1 address."""
    match = _CELL_RE.match(str(address).strip())
    if not match:
        raise ReconError("invalid cell address %r (expected e.g. D10)" % (address,))
    col_text, row_text = match.groups()
    row = int(row_text)
    if row < 1:
        raise ReconError("cell row must be >= 1: %r" % (address,))
    return row - 1, col_to_index(col_text)


def make_cell(row: int, col: int) -> str:
    """Build a 1-based A1 address from zero-based coordinates."""
    if row < 0 or col < 0:
        raise ReconError("cell coordinates must be >= 0")
    return "%s%s" % (index_to_col(col), row + 1)


def normalize_cell(address: str) -> str:
    row, col = parse_cell(address)
    return make_cell(row, col)


def money(value: Any, places: int = 2) -> Optional[Decimal]:
    """Parse a monetary value, rejecting NaN/Inf and normalising scale."""
    if value is None:
        return None
    if isinstance(value, Decimal):
        parsed = value
    elif isinstance(value, bool):
        return None
    elif isinstance(value, float):
        parsed = Decimal(str(value))
    else:
        text = str(value).strip().replace(",", "").replace(" ", "")
        if not text:
            return None
        parsed = Decimal(text)
    if not parsed.is_finite():
        raise ReconError("non-finite monetary value %r" % (value,))
    quantum = Decimal(1).scaleb(-places)
    return parsed.quantize(quantum)


def money_text(value: Optional[Decimal]) -> Optional[str]:
    return None if value is None else format(value, "f")


def normalize_side(value: Any) -> Optional[str]:
    """Normalise common debit/credit spellings, including Chinese labels."""
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    aliases = {
        "d": "debit",
        "dr": "debit",
        "debit": "debit",
        "借": "debit",
        "借方": "debit",
        "借记": "debit",
        "c": "credit",
        "cr": "credit",
        "credit": "credit",
        "贷": "credit",
        "贷方": "credit",
        "贷记": "credit",
    }
    return aliases.get(text, text)


def text_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def key_text(value: Any) -> str:
    return re.sub(r"\s+", " ", text_value(value)).strip().lower()


@dataclasses.dataclass(frozen=True)
class Layout:
    """Column layout for a ledger sheet.  Values are column letters."""

    txn: str = "A"
    date: str = "B"
    description: str = "C"
    amount: str = "D"
    side: str = "E"
    document: str = "F"

    def validate(self) -> "Layout":
        for name in ("txn", "date", "description", "amount", "side", "document"):
            getattr(self, name)
            col_to_index(getattr(self, name))
        return self

    @classmethod
    def from_spec(cls, spec: Optional[str] = None, **overrides: str) -> "Layout":
        values: Dict[str, str] = {}
        if spec:
            for part in str(spec).split(","):
                if not part.strip():
                    continue
                if "=" not in part:
                    raise ReconError("layout item %r is not name=COLUMN" % (part,))
                key, value = part.split("=", 1)
                key = key.strip().lower()
                aliases = {"desc": "description", "doc": "document", "transaction": "txn"}
                key = aliases.get(key, key)
                if key not in {"txn", "date", "description", "amount", "side", "document"}:
                    raise ReconError("unknown layout field %r" % (key,))
                values[key] = value.strip().upper()
        values.update({k: v for k, v in overrides.items() if v})
        return cls(**values).validate()

    def to_dict(self) -> Dict[str, str]:
        return dataclasses.asdict(self)


@dataclasses.dataclass
class LedgerRow:
    """One data row in a worksheet, retaining its current A1 amount address."""

    page_id: str
    sheet: str
    row: int  # 1-based
    txn: str = ""
    date: Any = None
    description: str = ""
    amount: Optional[Decimal] = None
    side: Optional[str] = None
    document: str = ""
    amount_cell: str = ""
    values: Dict[str, Any] = dataclasses.field(default_factory=dict)

    def cell(self, layout: Layout) -> str:
        return make_cell(self.row - 1, col_to_index(layout.amount))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "page_id": self.page_id,
            "sheet": self.sheet,
            "row": self.row,
            "cell": self.amount_cell,
            "txn": self.txn,
            "date": text_value(self.date),
            "description": self.description,
            "amount": money_text(self.amount),
            "side": self.side,
            "document": self.document,
        }

    def identity_keys(self) -> List[Tuple[str, str]]:
        keys = []
        if self.document:
            keys.append(("document", key_text(self.document)))
        if self.txn:
            keys.append(("txn", key_text(self.txn)))
        return keys


@dataclasses.dataclass
class Page:
    """A worksheet read from a published workbook."""

    page_id: str
    sheet: str
    path: str
    layout: Layout
    rows: List[LedgerRow] = dataclasses.field(default_factory=list)
    revision: Optional[str] = None

    def __post_init__(self) -> None:
        for row in self.rows:
            row.amount_cell = row.cell(self.layout)

    def row_at_cell(self, address: str) -> Optional[LedgerRow]:
        target = normalize_cell(address)
        row_number = parse_cell(target)[0] + 1
        for row in self.rows:
            if row.row == row_number:
                return row
        return None

    def rows_at_cell(self, address: str) -> List[LedgerRow]:
        row = self.row_at_cell(address)
        return [] if row is None else [row]

    def rows_matching(
        self,
        *,
        txn: Optional[str] = None,
        document: Optional[str] = None,
        amount: Optional[Decimal] = None,
    ) -> List[LedgerRow]:
        found = []
        for row in self.rows:
            if txn and key_text(row.txn) != key_text(txn):
                continue
            if document and key_text(row.document) != key_text(document):
                continue
            if amount is not None and row.amount != amount:
                continue
            found.append(row)
        return found

    def to_dict(self, include_values: bool = False) -> Dict[str, Any]:
        result = {
            "page_id": self.page_id,
            "sheet": self.sheet,
            "path": self.path,
            "layout": self.layout.to_dict(),
            "revision": self.revision,
            "rows": [row.to_dict() for row in self.rows],
        }
        return result


@dataclasses.dataclass
class ErrataEntry:
    """One correction line from the TXT errata."""

    errata_id: str
    cell: str
    page_id: Optional[str] = None
    sheet: Optional[str] = None
    txn: str = ""
    old: Optional[Decimal] = None
    new: Optional[Decimal] = None
    side: Optional[str] = None
    pair_id: str = ""
    document: str = ""
    approval_id: str = ""
    ticket_id: str = ""
    permit_id: str = ""
    source_line: int = 0
    raw: Dict[str, Any] = dataclasses.field(default_factory=dict)

    def __post_init__(self) -> None:
        self.cell = normalize_cell(self.cell)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "errata_id": self.errata_id,
            "page_id": self.page_id,
            "sheet": self.sheet,
            "cell": self.cell,
            "txn": self.txn,
            "old": money_text(self.old),
            "new": money_text(self.new),
            "side": self.side,
            "pair_id": self.pair_id,
            "document": self.document,
            "approval_id": self.approval_id,
            "ticket_id": self.ticket_id,
            "permit_id": self.permit_id,
            "source_line": self.source_line,
        }


@dataclasses.dataclass
class MovementPermit:
    """A signed permission to treat an old cell as a current cell."""

    permit_id: str
    from_cell: str
    to_cell: str
    page_id: Optional[str] = None
    sheet: Optional[str] = None
    txn: str = ""
    document: str = ""
    amount: Optional[Decimal] = None
    scope: List[str] = dataclasses.field(default_factory=list)
    signed_by: str = ""
    signed_at: str = ""
    signature: str = ""
    raw: Dict[str, Any] = dataclasses.field(default_factory=dict)

    def __post_init__(self) -> None:
        self.from_cell = normalize_cell(self.from_cell)
        self.to_cell = normalize_cell(self.to_cell)

    @property
    def signed(self) -> bool:
        return bool(self.signature.strip())

    def canonical_payload(self) -> Dict[str, Any]:
        return {
            "permit_id": self.permit_id,
            "page_id": self.page_id,
            "sheet": self.sheet,
            "from_cell": self.from_cell,
            "to_cell": self.to_cell,
            "txn": self.txn,
            "document": self.document,
            "amount": money_text(self.amount),
            "scope": list(self.scope),
            "signed_by": self.signed_by,
            "signed_at": self.signed_at,
        }

    def verify(self, secret: Optional[str] = None) -> Optional[bool]:
        """Verify an HMAC if a secret is supplied.

        Returns ``None`` when no secret is available, ``True``/``False`` when
        it is.  A permit without a signature is never considered signed.
        """
        if not self.signed:
            return False
        if secret is None:
            return None
        payload = json.dumps(
            self.canonical_payload(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        expected = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, self.signature.strip().lower())

    def to_dict(self) -> Dict[str, Any]:
        return {
            "permit_id": self.permit_id,
            "page_id": self.page_id,
            "sheet": self.sheet,
            "from_cell": self.from_cell,
            "to_cell": self.to_cell,
            "txn": self.txn,
            "document": self.document,
            "amount": money_text(self.amount),
            "scope": list(self.scope),
            "signed_by": self.signed_by,
            "signed_at": self.signed_at,
            "signature": self.signature,
            "signed": self.signed,
        }


@dataclasses.dataclass
class Approval:
    """An approval already registered in the workflow journal."""

    approval_id: str
    approval_key: str = ""
    ticket_id: str = ""
    pair_id: str = ""
    side: Optional[str] = None
    amount: Optional[Decimal] = None
    document: str = ""
    status: str = "approved"
    processed_at: str = ""
    signature: str = ""
    raw: Dict[str, Any] = dataclasses.field(default_factory=dict)

    def __post_init__(self) -> None:
        self.side = normalize_side(self.side)
        if not self.approval_key:
            self.approval_key = self.approval_id

    @property
    def is_processed(self) -> bool:
        return self.status.lower() in {"processed", "posted", "issued", "settled"}

    def to_dict(self) -> Dict[str, Any]:
        return {
            "approval_id": self.approval_id,
            "approval_key": self.approval_key,
            "ticket_id": self.ticket_id,
            "pair_id": self.pair_id,
            "side": self.side,
            "amount": money_text(self.amount),
            "document": self.document,
            "status": self.status,
            "processed_at": self.processed_at,
            "signature": self.signature,
        }


@dataclasses.dataclass
class Candidate:
    page_id: str
    sheet: str
    cell: str
    row: int
    txn: str
    document: str
    amount: Optional[Decimal]
    source: str
    detail: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "page_id": self.page_id,
            "sheet": self.sheet,
            "cell": self.cell,
            "row": self.row,
            "txn": self.txn,
            "document": self.document,
            "amount": money_text(self.amount),
            "source": self.source,
            "detail": self.detail,
        }


@dataclasses.dataclass
class OriginRecord:
    """Maps an original-document cell to its location in the current sheet."""

    page_id: str
    sheet: str
    original_cell: str
    txn: str
    document: str
    original_amount: Optional[Decimal]
    current_page_id: Optional[str]
    current_sheet: Optional[str]
    current_cell: Optional[str]
    current_amount: Optional[Decimal]
    status: str
    detail: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "page_id": self.page_id,
            "sheet": self.sheet,
            "original_cell": self.original_cell,
            "txn": self.txn,
            "document": self.document,
            "original_amount": money_text(self.original_amount),
            "current_page_id": self.current_page_id,
            "current_sheet": self.current_sheet,
            "current_cell": self.current_cell,
            "current_amount": money_text(self.current_amount),
            "status": self.status,
            "detail": self.detail,
        }


@dataclasses.dataclass
class Resolution:
    entry: ErrataEntry
    status: str
    adopted: bool
    reason: str
    original: Optional[OriginRecord] = None
    current: Optional[Candidate] = None
    candidates: List[Candidate] = dataclasses.field(default_factory=list)
    prior_approvals: List[Approval] = dataclasses.field(default_factory=list)
    detail: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "errata_id": self.entry.errata_id,
            "status": self.status,
            "adopted": self.adopted,
            "reason": self.reason,
            "original": None if self.original is None else self.original.to_dict(),
            "current": None if self.current is None else self.current.to_dict(),
            "candidates": [candidate.to_dict() for candidate in self.candidates],
            "prior_approvals": [approval.to_dict() for approval in self.prior_approvals],
            "detail": self.detail,
            "side": self.entry.side,
            "pair_id": self.entry.pair_id,
            "old": money_text(self.entry.old),
            "new": money_text(self.entry.new),
            "approval_id": self.entry.approval_id,
            "ticket_id": self.entry.ticket_id,
        }


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def coerce_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [text_value(item) for item in value if text_value(item)]
    text = text_value(value)
    if not text:
        return []
    return [part.strip() for part in re.split(r"[;,|]", text) if part.strip()]
