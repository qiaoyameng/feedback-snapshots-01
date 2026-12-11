"""Core data model and amount rules for the settlement sample contracts.

Two export contracts are modelled:

* plain display (legacy): UTF-8 two-column table ``id,amount``; the id is
  always rendered as text and text amounts are preserved verbatim.
* settlement raw value: segmented, revisioned export that keeps the source
  id type, the source amount and its unit so reports can be downloaded and
  posted (入账) again.
"""

import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import List, Optional, Union

# Source kinds as stored in the database.
KIND_TEXT = "text"
KIND_INTEGER = "integer"

# Amount units exposed by the settlement raw-value contract.
UNIT_YUAN = "yuan"
UNIT_FEN = "fen"

# Text amounts: at most 8 integer digits and at most 3 fraction digits.
TEXT_AMOUNT_RE = re.compile(r"\d{1,8}(\.\d{1,3})?")

MILLI_PER_YUAN = 1000
MILLI_PER_FEN = 10


class InvalidAmount(ValueError):
    """Raised when a source amount cannot be posted."""


@dataclass
class Record:
    """One row of the settlement raw-value contract."""

    seq: int
    id_kind: str  # KIND_TEXT or KIND_INTEGER (source id type)
    id_value: str  # canonical text form of the id, e.g. "007" or "7"
    amount_kind: str  # KIND_TEXT (yuan text) or KIND_INTEGER (fen)
    amount: Union[str, int]  # raw source amount: "1.230" or 123
    unit: str  # UNIT_YUAN or UNIT_FEN
    note: Optional[str] = None

    @property
    def posted_milli(self) -> int:
        """Postable amount in 1/1000 yuan; raises InvalidAmount if invalid."""
        if self.amount_kind == KIND_TEXT:
            return text_amount_to_milli(self.amount)  # type: ignore[arg-type]
        return fen_to_milli(int(self.amount))


@dataclass
class Segment:
    """One numbered chunk of a settlement revision."""

    revision: int
    index: int
    rows: List[Record] = field(default_factory=list)


def validate_text_amount(text: str) -> bool:
    """A text amount allows up to 8 integer and 3 fraction digits."""
    return TEXT_AMOUNT_RE.fullmatch(text) is not None


def text_amount_to_milli(text: str) -> int:
    """Convert a yuan text amount to 1/1000 yuan, validating the format."""
    if not validate_text_amount(text):
        raise InvalidAmount(f"invalid text amount: {text!r}")
    return int(Decimal(text) * MILLI_PER_YUAN)


def fen_to_milli(fen: int) -> int:
    return fen * MILLI_PER_FEN


def display_amount(amount_kind: str, amount: Union[str, int]) -> str:
    """Amount column of the plain/new display contracts.

    Text amounts are preserved verbatim ("1.230" stays "1.230"); integer fen
    amounts are rendered as yuan with two decimals (123 -> "1.23").
    """
    if amount_kind == KIND_TEXT:
        return str(amount)
    fen = int(amount)
    sign = "-" if fen < 0 else ""
    fen = abs(fen)
    return f"{sign}{fen // 100}.{fen % 100:02d}"


def format_milli(milli: int) -> str:
    """Render 1/1000 yuan as yuan text, trimming trailing zeros."""
    sign = "-" if milli < 0 else ""
    milli = abs(milli)
    yuan, frac = divmod(milli, MILLI_PER_YUAN)
    if frac == 0:
        return f"{sign}{yuan}"
    return f"{sign}{yuan}.{f'{frac:03d}'.rstrip('0')}"
