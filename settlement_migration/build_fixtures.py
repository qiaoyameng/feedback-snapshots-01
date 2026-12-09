"""Build the incoming settlement documents and the signing ledger.

Run once to (re)create ``settlement_migration/incoming/``:

    python -m settlement_migration.build_fixtures

The fixtures encode every edge case from the migration brief:

* legacy .xls pages whose crew is carried by a merged title (one title spans
  two physical rows, i.e. it extends exactly onto the next line),
* a new two-column page and a transition page mixing both layouts,
* typographic blank rows inside a crew section,
* two crews displaying the same name (综合班) but carrying different codes,
* signed default unit, an explicit per-trade unit, a default revocation and a
* valid per-trade re-sign after that revocation,
* a correction re-send of one trade and an unattributable stray trade.
"""

import csv
import os

from .mini_xls import write_workbook
from .models import EventType, RowRange, SigningEvent

HERE = os.path.dirname(os.path.abspath(__file__))
INCOMING = os.path.join(HERE, "incoming")

LEGACY_DOC = "legacy-2026-q1"
TRANSITION_DOC = "transition-2026-q1"
NEW_DOC = "new-2026-q1"

LEGACY_SHEET = "第一页"
TRANSITION_SHEET = "过渡页"
NEW_SHEET = "第三页"

HEADER = ["班组编号", "班组名称", "交易号", "单位", "数量", "金额"]


def _legacy_sheet():
    rows = [
        ["综合班(G-CREW-01)", "", "", ""],          # r0 merged title anchor
        ["", "", "", ""],                            # r1 covered by the merge
        ["T-1001", "", 100, 1000],                   # r2
        ["", "", "", ""],                            # r3 typographic blank
        ["T-1002", "", 5, 2000],                     # r4
        ["T-1001", "", 100, 1100],                   # r5 correction re-send
        ["T-1003", "", 7, 300],                      # r6 default revoked
        ["T-1004", "", 8, 400],                      # r7 valid re-sign
        ["小计-综合班", "", "", ""],                 # r8
        ["乙班(G-BETA-1)", "", "", ""],              # r9 merged title
        ["T-2001", "", 30, 500],                     # r10
        ["T-2002", "千克", 3, 150],                  # r11 row unit beats default
        ["小计-乙班", "", "", ""],                   # r12
    ]
    merged = [
        (0, 2, 0, 4),    # 综合班 title extends exactly onto the next row
        (9, 10, 0, 4),   # 乙班 title, single row
    ]
    return {"name": LEGACY_SHEET, "rows": rows, "merged": merged}


def _transition_sheet():
    rows = [
        ["丁班(G-DELTA-1)", "", "", "", "", ""],     # r0 legacy merged title
        ["T-4001", "", 12, 600, "", ""],             # r1
        ["", "", "", "", "", ""],                    # r2 typographic blank
        ["小计-丁班", "", "", "", "", ""],           # r3
        HEADER,                                      # r4 two-column header
        ["G-EPSILON-1", "戊班", "T-5001", "千克", 9, 90],   # r5
        ["T-9999", "", 3, 30, "", ""],               # r6 unattributable stray
        ["G-EPSILON-1", "戊班", "T-5002", "", 4, 40],       # r7
        ["小计-戊班", "", "", "", "", ""],           # r8
    ]
    merged = [(0, 1, 0, 6)]
    return {"name": TRANSITION_SHEET, "rows": rows, "merged": merged}


def _new_sheet():
    rows = [
        HEADER,                                                  # r0
        ["G-CREW-02", "综合班", "T-3001", "", 50, 700],          # r1 same name
        ["G-CREW-02", "综合班", "T-3002", "吨", 2, 200],         # r2
        ["小计-综合班", "", "", "", "", ""],                     # r3
        ["G-GAMMA-1", "丙班", "T-3003", "", 1, 10],             # r4
        ["小计-丙班", "", "", "", "", ""],                       # r5
    ]
    return {"name": NEW_SHEET, "rows": rows, "merged": []}


def signing_events():
    def ref(doc, sheet, rowx):
        return f"{doc}!{sheet}!r{rowx}"

    return [
        SigningEvent(
            event_id="E1", seq=1, event_type=EventType.SIGN_DEFAULT,
            group_code="G-CREW-01", doc_id=LEGACY_DOC,
            sheet_name=LEGACY_SHEET, covered_range=RowRange(2, 8),
            unit="千克",
        ),
        SigningEvent(
            event_id="E2", seq=2, event_type=EventType.SIGN_UNIT,
            group_code="G-CREW-01", doc_id=LEGACY_DOC,
            sheet_name=LEGACY_SHEET, covered_range=RowRange(2, 8),
            txn_ref=ref(LEGACY_DOC, LEGACY_SHEET, 4), unit="吨",
        ),
        SigningEvent(
            event_id="E3", seq=3, event_type=EventType.REVOKE_DEFAULT,
            group_code="G-CREW-01", doc_id=LEGACY_DOC,
            sheet_name=LEGACY_SHEET, covered_range=RowRange(6, 8),
        ),
        SigningEvent(
            event_id="E4", seq=4, event_type=EventType.RESIGN_UNIT,
            group_code="G-CREW-01", doc_id=LEGACY_DOC,
            sheet_name=LEGACY_SHEET, covered_range=RowRange(6, 8),
            txn_ref=ref(LEGACY_DOC, LEGACY_SHEET, 7), unit="千克",
        ),
        # Duplicate delivery of E1: same event id, must be applied once.
        SigningEvent(
            event_id="E1", seq=99, event_type=EventType.SIGN_DEFAULT,
            group_code="G-CREW-01", doc_id=LEGACY_DOC,
            sheet_name=LEGACY_SHEET, covered_range=RowRange(2, 8),
            unit="千克",
        ),
        SigningEvent(
            event_id="E6", seq=6, event_type=EventType.SIGN_DEFAULT,
            group_code="G-BETA-1", doc_id=LEGACY_DOC,
            sheet_name=LEGACY_SHEET, covered_range=RowRange(10, 12),
            unit="克",
        ),
        SigningEvent(
            event_id="E7", seq=7, event_type=EventType.SIGN_DEFAULT,
            group_code="G-DELTA-1", doc_id=TRANSITION_DOC,
            sheet_name=TRANSITION_SHEET, covered_range=RowRange(1, 3),
            unit="千克",
        ),
    ]


def write_signing_csv(events, path):
    fields = [
        "event_id", "seq", "event_type", "group_code", "doc_id",
        "sheet_name", "row_lo", "row_hi", "txn_ref", "unit",
    ]
    with open(path, "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for event in events:
            writer.writerow({
                "event_id": event.event_id,
                "seq": event.seq,
                "event_type": event.event_type.value,
                "group_code": event.group_code,
                "doc_id": event.doc_id,
                "sheet_name": event.sheet_name,
                "row_lo": event.covered_range.row_lo,
                "row_hi": event.covered_range.row_hi,
                "txn_ref": event.txn_ref or "",
                "unit": event.unit or "",
            })


def build(incoming_dir=INCOMING):
    os.makedirs(incoming_dir, exist_ok=True)
    write_workbook(
        os.path.join(incoming_dir, "legacy_settlement.xls"),
        [_legacy_sheet()],
    )
    write_workbook(
        os.path.join(incoming_dir, "transition_mixed.xls"),
        [_transition_sheet()],
    )
    write_workbook(
        os.path.join(incoming_dir, "new_settlement.xls"),
        [_new_sheet()],
    )
    events = signing_events()
    write_signing_csv(
        events, os.path.join(incoming_dir, "signing_events.csv"),
    )
    return events


if __name__ == "__main__":
    build()
    print("fixtures written to", INCOMING)
