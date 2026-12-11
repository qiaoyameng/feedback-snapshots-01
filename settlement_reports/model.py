"""Domain model for the two settlement report exits.

The old exit is a thin wrapper over ``databases.Database.fetch_val`` and keeps
the driver's raw scalar contract: ``None`` for a missing value (no row, SQL
``NULL`` or an aggregate over no input) and the integer ``0`` for a genuine
zero.

The new exit reads multiple columns with ``fetch_all`` / ``fetch_one`` and
emits a structured settlement document.  It keeps the three formerly
indistinguishable blank cases apart:

* the detail query returned zero rows;
* a detail row exists but its amount is SQL ``NULL`` (amount unknown);
* an aggregate returned one row whose count is ``0`` / total is ``NULL``.

A legal zero amount is a first-class ``explicit_zero`` state and must never
be collapsed into the blank/unknown path.
"""

from __future__ import annotations

import dataclasses
import datetime as _dt
import hashlib
import json
import uuid
from typing import Any, Optional

EXIT_SCALAR = "scalar"
EXIT_STRUCTURED = "structured"

AMOUNT_KNOWN = "known"
AMOUNT_ZERO = "zero"
AMOUNT_UNKNOWN = "unknown"

TOTAL_KNOWN = "known"
TOTAL_EXPLICIT_ZERO = "explicit_zero"
TOTAL_UNKNOWN = "unknown"
TOTAL_AGGREGATE_MISSING = "aggregate_missing"

STATUS_EMPTY = "empty"
STATUS_SETTLED_ZERO = "settled_zero"
STATUS_AMOUNT_UNKNOWN = "amount_unknown"
STATUS_SETTLED = "settled"

RECEIPT_SCHEMA_VERSION = 1


def utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


def new_receipt_id() -> str:
    return f"rcpt_{uuid.uuid4().hex}"


def new_export_id() -> str:
    return f"export_{uuid.uuid4().hex}"


def canonical_json(payload: Any) -> str:
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=_json_default,
    )


def _json_default(value: Any) -> Any:
    if dataclasses.is_dataclass(value):
        return dataclasses.asdict(value)
    if isinstance(value, (_dt.datetime, _dt.date)):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def query_fingerprint(kind: str, query: str, values: Optional[dict]) -> str:
    payload = {"kind": kind, "query": " ".join(query.split()), "values": values or {}}
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()[:16]


def classify_amount(value: Optional[int]) -> str:
    """Classify one raw amount column value without touching ``0``."""
    if value is None:
        return AMOUNT_UNKNOWN
    if value == 0:
        return AMOUNT_ZERO
    return AMOUNT_KNOWN


@dataclasses.dataclass(frozen=True)
class DetailItem:
    detail_id: Optional[int]
    group_id: str
    amount: Optional[int]
    amount_state: str
    signed: bool = True

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class AggregateSnapshot:
    row_returned: bool
    detail_count: Optional[int]
    non_null_amount_count: Optional[int]
    amount_total: Optional[int]
    total_state: str

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass
class GroupSettlement:
    group_id: str
    detail_query_returned_rows: int
    aggregate: AggregateSnapshot
    details: list[dict[str, Any]]
    received_detail_count: int
    amount_total: Optional[int]
    amount_known: bool
    total_state: str
    status: str
    count_channel_consistent: bool
    query_fingerprint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_id": self.group_id,
            "exit": EXIT_STRUCTURED,
            "status": self.status,
            "detail_query_returned_rows": self.detail_query_returned_rows,
            "aggregate_row_returned": self.aggregate.row_returned,
            "aggregate": self.aggregate.to_dict(),
            "details": self.details,
            "received_detail_count": self.received_detail_count,
            "amount_total": self.amount_total,
            "amount_known": self.amount_known,
            "total_state": self.total_state,
            "count_channel_consistent": self.count_channel_consistent,
            "query_fingerprint": self.query_fingerprint,
        }


def classify_group(
    group_id: str,
    detail_records: list[Any],
    aggregate_record: Any,
    fingerprint: str,
) -> GroupSettlement:
    """Merge the two independent read channels into one settlement view.

    The detail channel and the aggregate channel are never collapsed into a
    single list: an aggregate row is not a signed detail.
    """
    details: list[DetailItem] = []
    for record in detail_records:
        amount = record["amount"]
        signed_raw = record["signed"] if "signed" in record.keys() else 1
        details.append(
            DetailItem(
                detail_id=record["detail_id"],
                group_id=record["group_id"],
                amount=amount,
                amount_state=classify_amount(amount),
                signed=bool(signed_raw),
            )
        )

    detail_rows = len(details)

    if aggregate_record is None:
        aggregate = AggregateSnapshot(
            row_returned=False,
            detail_count=None,
            non_null_amount_count=None,
            amount_total=None,
            total_state=TOTAL_AGGREGATE_MISSING,
        )
    else:
        detail_count = int(aggregate_record["detail_count"])
        non_null_count = int(aggregate_record["non_null_amount_count"])
        amount_total = aggregate_record["amount_total"]
        if amount_total is None:
            total_state = TOTAL_UNKNOWN
        elif amount_total == 0:
            total_state = TOTAL_EXPLICIT_ZERO
        else:
            total_state = TOTAL_KNOWN
        aggregate = AggregateSnapshot(
            row_returned=True,
            detail_count=detail_count,
            non_null_amount_count=non_null_count,
            amount_total=amount_total,
            total_state=total_state,
        )

    received_count = (
        aggregate.detail_count
        if aggregate.detail_count is not None
        else detail_rows
    )
    amount_known = aggregate.row_returned and aggregate.amount_total is not None
    consistent = detail_rows == received_count

    if detail_rows == 0 and received_count == 0:
        status = STATUS_EMPTY
    elif aggregate.total_state == TOTAL_EXPLICIT_ZERO and received_count > 0:
        status = STATUS_SETTLED_ZERO
    elif aggregate.total_state == TOTAL_UNKNOWN and received_count > 0:
        status = STATUS_AMOUNT_UNKNOWN
    else:
        status = STATUS_SETTLED

    return GroupSettlement(
        group_id=group_id,
        detail_query_returned_rows=detail_rows,
        aggregate=aggregate,
        details=[item.to_dict() for item in details],
        received_detail_count=received_count,
        amount_total=aggregate.amount_total,
        amount_known=amount_known,
        total_state=aggregate.total_state,
        status=status,
        count_channel_consistent=consistent,
        query_fingerprint=fingerprint,
    )
