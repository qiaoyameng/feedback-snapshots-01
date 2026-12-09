"""Load signed instructions from the signing ledger CSV."""

import csv

from .models import EventType, RowRange, SigningEvent


def load_signing_events(path):
    events = []
    with open(path, newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            events.append(SigningEvent(
                event_id=row["event_id"],
                seq=int(row["seq"]),
                event_type=EventType(row["event_type"]),
                group_code=row["group_code"],
                covered_range=RowRange(
                    int(row["row_lo"]), int(row["row_hi"]),
                ),
                txn_ref=row.get("txn_ref") or None,
                unit=row.get("unit") or None,
                doc_id=row.get("doc_id", ""),
                sheet_name=row.get("sheet_name", ""),
            ))
    return events
