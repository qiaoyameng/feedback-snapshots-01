"""Export rendering for the plain display and settlement raw-value contracts.

* plain display (legacy): UTF-8 CSV ``id,amount`` — no note column.
* new display: UTF-8 CSV ``id,amount,note`` — a valid empty note ``""``
  renders as an empty field while SQL NULL renders as ``(NULL)``.
* settlement raw value: one JSON document per segment, keeping the source
  id type, source amount and unit so segments can be downloaded, reopened
  and posted again.
"""

import csv
import io
import json
from typing import List, Union

from .model import KIND_INTEGER, KIND_TEXT, UNIT_FEN, UNIT_YUAN, Record, Segment
from .model import display_amount

SEGMENT_CONTRACT = "settlement-raw/v1"
NULL_NOTE_DISPLAY = "(NULL)"

_ID_TYPE_TO_KIND = {"string": KIND_TEXT, "integer": KIND_INTEGER}
_KIND_TO_ID_TYPE = {v: k for k, v in _ID_TYPE_TO_KIND.items()}


def render_plain(rows: List[Record]) -> str:
    """Legacy two-column report; ids always render as text."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["id", "amount"])
    for row in rows:
        writer.writerow([row.id_value, display_amount(row.amount_kind, row.amount)])
    return out.getvalue()


def render_display(rows: List[Record]) -> str:
    """New three-column report with distinct empty-string/NULL note states."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["id", "amount", "note"])
    for row in rows:
        note = NULL_NOTE_DISPLAY if row.note is None else row.note
        writer.writerow(
            [row.id_value, display_amount(row.amount_kind, row.amount), note]
        )
    return out.getvalue()


def _record_to_json(row: Record) -> dict:
    source_id: Union[str, int]
    if row.id_kind == KIND_INTEGER:
        source_id = int(row.id_value)
    else:
        source_id = row.id_value
    amount: Union[str, int]
    if row.amount_kind == KIND_TEXT:
        amount = str(row.amount)
    else:
        amount = int(row.amount)
    return {
        "seq": row.seq,
        "id": source_id,
        "id_type": _KIND_TO_ID_TYPE[row.id_kind],
        "amount": amount,
        "amount_type": "string" if row.amount_kind == KIND_TEXT else "integer",
        "unit": row.unit,
    }


def render_segment(segment: Segment) -> str:
    """Serialize one settlement segment to a downloadable JSON document."""
    payload = {
        "contract": SEGMENT_CONTRACT,
        "revision": segment.revision,
        "segment": segment.index,
        "rows": [_record_to_json(row) for row in segment.rows],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def _record_from_json(data: dict) -> Record:
    id_kind = _ID_TYPE_TO_KIND[data["id_type"]]
    source_id = data["id"]
    if id_kind == KIND_INTEGER:
        if isinstance(source_id, bool) or not isinstance(source_id, int):
            raise ValueError(f"integer id expected, got {source_id!r}")
        id_value = str(source_id)
    else:
        if not isinstance(source_id, str):
            raise ValueError(f"string id expected, got {source_id!r}")
        id_value = source_id
    amount = data["amount"]
    if data["amount_type"] == "string":
        if not isinstance(amount, str):
            raise ValueError(f"string amount expected, got {amount!r}")
        amount_kind = KIND_TEXT
        unit = UNIT_YUAN
    else:
        if isinstance(amount, bool) or not isinstance(amount, int):
            raise ValueError(f"integer amount expected, got {amount!r}")
        amount_kind = KIND_INTEGER
        unit = UNIT_FEN
    if data["unit"] != unit:
        raise ValueError(f"unit {data['unit']!r} does not match amount type")
    return Record(
        seq=int(data["seq"]),
        id_kind=id_kind,
        id_value=id_value,
        amount_kind=amount_kind,
        amount=amount,
        unit=unit,
    )


def parse_segment(text: str) -> Segment:
    """Reopen a downloaded settlement segment, preserving source types."""
    payload = json.loads(text)
    if payload.get("contract") != SEGMENT_CONTRACT:
        raise ValueError(f"unknown contract: {payload.get('contract')!r}")
    rows = [_record_from_json(item) for item in payload["rows"]]
    return Segment(
        revision=int(payload["revision"]),
        index=int(payload["segment"]),
        rows=rows,
    )
