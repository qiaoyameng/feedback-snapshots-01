"""Domain value objects for warehouse positions and extended allocations."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence, Tuple, Union

POSITION_TEXT_RE = re.compile(
    r"^\s*(?P<warehouse>[A-Za-z0-9][A-Za-z0-9 _-]*?)\s*[/:]\s*"
    r"(?P<bin>\d+)\s*$"
)
RANGE_TEXT_RE = re.compile(
    r"^\s*(?P<warehouse>[A-Za-z0-9][A-Za-z0-9 _-]*?)\s*[/:]\s*"
    r"(?P<start>\d+)\s*(?:\s*[-–~至]\s*|\.\.)\s*(?P<end>\d+)\s*$"
)
VERSION_PREFIX_RE = re.compile(r"^\s*(?:v|V|version|Version|第)?\s*(\d+)", re.UNICODE)

WAREHOUSE_KEYS = (
    "warehouse",
    "warehouse_code",
    "warehouse_id",
    "wh",
    "wh_code",
    "x-warehouse",
    "x_warehouse",
    "xwarehouse",
    "仓",
    "仓库",
    "仓库编号",
)
BIN_KEYS = (
    "bin",
    "bin_no",
    "bin_number",
    "binnumber",
    "bin_id",
    "location_bin",
    "bin_code",
    "x-bin",
    "x_bin",
    "xbin",
    "货位",
    "货位号",
    "仓位",
    "仓位号",
)
POSITION_KEYS = ("position", "location", "slot", "position_code", "location_code", "仓位")
APPROVAL_KEYS = (
    "approval_no",
    "approval_id",
    "approval_number",
    "approval",
    "approved_no",
    "approval_ref",
    "批准号",
    "审批号",
)
VERSION_KEYS = (
    "version",
    "version_no",
    "version_number",
    "revision",
    "revision_no",
    "revision_number",
    "edition",
    "rev",
    "版次",
    "版本",
)
SEGMENTS_KEYS = ("segments", "ranges", "range", "zones", "sections", "分段", "范围", "段")


def normalize_warehouse(value: Any) -> str:
    """Return the canonical warehouse token (upper-cased, whitespace trimmed)."""
    if value is None:
        raise ValueError("warehouse is required")
    text = str(value).strip()
    if not text:
        raise ValueError("warehouse must not be empty")
    return text.upper()


def parse_bin(value: Any) -> int:
    """Parse a bin number from an int or a numeric string."""
    if isinstance(value, bool):
        raise ValueError("bin must be a number, not a boolean")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    text = str(value).strip()
    match = re.search(r"\d+", text)
    if match is None:
        raise ValueError(f"invalid bin number: {value!r}")
    return int(match.group(0))


def parse_version(value: Any) -> Optional[int]:
    """Parse ``2``, ``"2"``, ``"v2"`` or ``"第2版"`` into an integer revision."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    text = str(value).strip()
    if not text:
        return None
    match = VERSION_PREFIX_RE.match(text)
    if match:
        return int(match.group(1))
    match = re.search(r"\d+", text)
    return int(match.group(0)) if match else None


@dataclass(frozen=True, order=True)
class Position:
    """A single ordinary warehouse position, rendered as ``B/4``."""

    warehouse: str
    bin: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "warehouse", normalize_warehouse(self.warehouse))
        object.__setattr__(self, "bin", parse_bin(self.bin))

    @classmethod
    def parse(cls, value: Any) -> "Position":
        """Build a position from ``"B/4"``, a mapping or a ``Position``."""
        if isinstance(value, Position):
            return value
        if isinstance(value, Mapping):
            warehouse = _first_present(value, WAREHOUSE_KEYS)
            bin_value = _first_present(value, BIN_KEYS)
            if warehouse is not None and bin_value is not None:
                return cls(warehouse=warehouse, bin=bin_value)
            for key in POSITION_KEYS:
                if key in value and value[key] is not None:
                    parsed = cls.parse(value[key])
                    return parsed
            raise ValueError(f"cannot parse position from mapping: {dict(value)!r}")
        if isinstance(value, (tuple, list)) and len(value) == 2:
            return cls(warehouse=value[0], bin=value[1])
        text = str(value).strip()
        match = POSITION_TEXT_RE.match(text)
        if match:
            return cls(warehouse=match.group("warehouse"), bin=match.group("bin"))
        raise ValueError(f"cannot parse position: {value!r}")

    def equivalent(self, other: Any) -> bool:
        """True when both declarations name the same warehouse and bin."""
        if not isinstance(other, Position):
            return False
        return self.warehouse == other.warehouse and self.bin == other.bin

    def contains_bin(self, bin_no: int) -> bool:
        return self.bin == parse_bin(bin_no)

    def to_dict(self) -> dict:
        return {"kind": "position", "warehouse": self.warehouse, "bin": self.bin}

    def __str__(self) -> str:
        return f"{self.warehouse}/{self.bin}"


@dataclass(frozen=True, order=True)
class BinRange:
    """An inclusive run of bins inside one warehouse (e.g. ``B`` bins 4..6)."""

    warehouse: str
    bin_start: int
    bin_end: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "warehouse", normalize_warehouse(self.warehouse))
        start = parse_bin(self.bin_start)
        end = parse_bin(self.bin_end)
        if start > end:
            start, end = end, start
        object.__setattr__(self, "bin_start", start)
        object.__setattr__(self, "bin_end", end)

    @classmethod
    def parse(cls, value: Any) -> "BinRange":
        if isinstance(value, BinRange):
            return value
        if isinstance(value, Mapping):
            warehouse = _first_present(value, WAREHOUSE_KEYS)
            start = _first_present(
                value,
                ("bin_start", "start", "bin_from", "from", "bin_begin", "起", "起始"),
            )
            end = _first_present(
                value,
                ("bin_end", "end", "bin_to", "to", "bin_finish", "止", "结束"),
            )
            if start is None and "bins" in value:
                bins = [parse_bin(item) for item in value["bins"]]
                if bins:
                    start, end = min(bins), max(bins)
            if warehouse is None:
                for key in POSITION_KEYS:
                    if key in value:
                        return cls.parse(value[key])
            if warehouse is not None and start is not None and end is not None:
                return cls(warehouse=warehouse, bin_start=start, bin_end=end)
            if warehouse is not None and start is not None and end is None and isinstance(start, int):
                return cls(warehouse=warehouse, bin_start=start, bin_end=start)
            raise ValueError(f"cannot parse bin range from mapping: {dict(value)!r}")
        if isinstance(value, (tuple, list)):
            if len(value) == 3:
                return cls(warehouse=value[0], bin_start=value[1], bin_end=value[2])
            if len(value) == 2:
                return cls(warehouse=value[0], bin_start=value[1], bin_end=value[1])
        text = str(value).strip()
        match = RANGE_TEXT_RE.match(text)
        if match:
            return cls(
                warehouse=match.group("warehouse"),
                bin_start=match.group("start"),
                bin_end=match.group("end"),
            )
        single = Position.parse(text)
        return cls(warehouse=single.warehouse, bin_start=single.bin, bin_end=single.bin)

    @property
    def bins(self) -> Tuple[int, ...]:
        return tuple(range(self.bin_start, self.bin_end + 1))

    def contains_bin(self, bin_no: Any) -> bool:
        return self.bin_start <= parse_bin(bin_no) <= self.bin_end

    def identity(self) -> Tuple[str, int, int]:
        return (self.warehouse, self.bin_start, self.bin_end)

    def to_dict(self) -> dict:
        return {
            "warehouse": self.warehouse,
            "bin_start": self.bin_start,
            "bin_end": self.bin_end,
            "bins": list(self.bins),
        }

    def __str__(self) -> str:
        if self.bin_start == self.bin_end:
            return f"{self.warehouse}/{self.bin_start}"
        return f"{self.warehouse}/{self.bin_start}-{self.bin_end}"


@dataclass(frozen=True)
class ExtendedAllocation:
    """An approved, versioned allocation spanning several bin ranges.

    Approval ``E-12`` revision 2 spans ``B/4-6`` and ``D/2-3`` and therefore
    cannot be represented by a single :class:`Position`.
    """

    approval_no: Optional[str]
    version: Optional[int]
    segments: Tuple[BinRange, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if self.approval_no is not None:
            object.__setattr__(self, "approval_no", str(self.approval_no).strip())
        if self.version is not None:
            object.__setattr__(self, "version", parse_version(self.version))
        segments = tuple(BinRange.parse(item) for item in self.segments)
        object.__setattr__(self, "segments", segments)
        if not segments:
            raise ValueError("extended allocation requires at least one segment")

    @classmethod
    def parse(cls, value: Any) -> "ExtendedAllocation":
        if isinstance(value, ExtendedAllocation):
            return value
        if isinstance(value, Mapping):
            approval = _first_present(value, APPROVAL_KEYS)
            version = _first_present(value, VERSION_KEYS)
            raw_segments = _first_present(value, SEGMENTS_KEYS)
            if raw_segments is None:
                ordinary = [value[key] for key in WAREHOUSE_KEYS if key in value]
                if ordinary and _first_present(value, BIN_KEYS) is not None:
                    raw_segments = [
                        {"warehouse": ordinary[0], **{
                            k: value[k] for k in BIN_KEYS if k in value
                        }}
                    ]
            if raw_segments is None:
                raise ValueError(f"extended allocation requires segments: {dict(value)!r}")
            if isinstance(raw_segments, (str, Mapping)):
                raw_segments = [raw_segments]
            segments = [BinRange.parse(item) for item in raw_segments]
            return cls(
                approval_no=approval if approval is not None else None,
                version=version,
                segments=tuple(segments),
            )
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            return cls(approval_no=None, version=None, segments=tuple(BinRange.parse(item) for item in value))
        raise ValueError(f"cannot parse extended allocation: {value!r}")

    @property
    def kind(self) -> str:
        return "extended"

    def all_positions(self) -> Tuple[Position, ...]:
        return tuple(
            Position(warehouse=segment.warehouse, bin=bin_no)
            for segment in self.segments
            for bin_no in segment.bins
        )

    def covers(self, position: Position) -> bool:
        return any(segment.warehouse == position.warehouse and segment.contains_bin(position.bin)
                   for segment in self.segments)

    def equivalent(self, other: Any) -> bool:
        if not isinstance(other, ExtendedAllocation):
            return False
        approval_self = (self.approval_no or "").strip().upper()
        approval_other = (other.approval_no or "").strip().upper()
        if approval_self != approval_other:
            return False
        if (self.version is None) != (other.version is None):
            return False
        if self.version is not None and self.version != other.version:
            return False
        return sorted(seg.identity() for seg in self.segments) == sorted(
            seg.identity() for seg in other.segments
        )

    def to_dict(self) -> dict:
        return {
            "kind": "extended",
            "approval_no": self.approval_no,
            "version": self.version,
            "segments": [segment.to_dict() for segment in self.segments],
        }

    def __str__(self) -> str:
        approval = self.approval_no or "EXT"
        version = f" v{self.version}" if self.version is not None else ""
        ranges = ", ".join(str(segment) for segment in self.segments)
        return f"{approval}{version}: {ranges}"


Allocation = Union[Position, ExtendedAllocation]


def allocations_equivalent(left: Allocation, right: Allocation) -> bool:
    """Structural equivalence used by the same-issue de-duplication rule."""
    if isinstance(left, Position) and isinstance(right, Position):
        return left.equivalent(right)
    if isinstance(left, ExtendedAllocation) and isinstance(right, ExtendedAllocation):
        return left.equivalent(right)
    return False


def parse_position(value: Any) -> Position:
    """Parse an ordinary position from ``"B/4"``, a mapping or a ``Position``."""
    return Position.parse(value)


def parse_allocation(value: Any) -> Allocation:
    """Parse either an ordinary position or an extended allocation."""
    if isinstance(value, (Position, ExtendedAllocation)):
        return value
    if isinstance(value, Mapping):
        if _first_present(value, SEGMENTS_KEYS) is not None or _first_present(value, APPROVAL_KEYS) is not None:
            return ExtendedAllocation.parse(value)
        return Position.parse(value)
    text = str(value).strip()
    if RANGE_TEXT_RE.match(text) or ("," in text and "/" in text):
        return ExtendedAllocation.parse([text])
    return Position.parse(text)


def _first_present(mapping: Mapping[str, Any], keys: Sequence[str]) -> Any:
    lowered = {str(key).strip().lower(): item for key, item in mapping.items()}
    for key in keys:
        candidate = lowered.get(key.strip().lower(), None)
        if candidate is not None:
            return candidate
    return None
