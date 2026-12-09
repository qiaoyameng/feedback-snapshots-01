"""Build the reconciliation fixtures used by the tests and the demo.

Run with a Python that can import ``xlwt``::

    python examples/errata/build_fixtures.py

The generated ``.xls`` files are committed so the test suite does not need
``xlwt``.  The sidecars (``.txt``/``.json``) are written next to them.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
SAMPLES = os.path.join(ROOT, "tests", "samples", "errata")

HEADER = ["TXN", "DATE", "DESCRIPTION", "AMOUNT", "SIDE", "DOCUMENT"]


def _write_sheet(workbook, name: str, rows):
    sheet = workbook.add_sheet(name)
    for column, title in enumerate(HEADER):
        sheet.write(0, column, title)
    for row_index, row in enumerate(rows, start=2):
        for column, value in enumerate(row):
            if value is not None:
                sheet.write(row_index - 1, column, value)
    return sheet


def _permit_signature(permit: dict, secret: str) -> str:
    payload = {
        "permit_id": permit["permit_id"],
        "page_id": permit.get("page_id"),
        "sheet": permit.get("sheet"),
        "from_cell": permit["from_cell"],
        "to_cell": permit["to_cell"],
        "txn": permit.get("txn", ""),
        "document": permit.get("document", ""),
        "amount": permit.get("amount"),
        "scope": list(permit.get("scope", [])),
        "signed_by": permit.get("signed_by", ""),
        "signed_at": permit.get("signed_at", ""),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hmac.new(secret.encode("utf-8"), encoded, hashlib.sha256).hexdigest()


def build() -> None:
    import xlwt  # imported late so importing this module never needs it

    os.makedirs(SAMPLES, exist_ok=True)

    main_rows = [
        ["T-001", "2026-01-02", "Opening balance", 100.00, "debit", "DOC-001"],
        ["T-002", "2026-01-03", "Opening balance", 100.00, "credit", "DOC-002"],
        ["T-003", "2026-01-04", "Freight", 40.00, "debit", "DOC-003"],
        ["T-004", "2026-01-05", "Freight accrual", 40.00, "credit", "DOC-004"],
        ["T-005", "2026-01-06", "Duty", 60.00, "debit", "DOC-005"],
        ["T-006", "2026-01-07", "Duty accrual", 60.00, "credit", "DOC-006"],
        ["T-007", "2026-01-08", "Insurance", 25.00, "debit", "DOC-007"],
        ["T-008", "2026-01-09", "Insurance accrual", 25.00, "credit", "DOC-008"],
        # D10 now belongs to a newly inserted transaction.
        ["T-900", "2026-01-20", "Inserted late adjustment", 75.00, "debit", "DOC-900"],
        # D11 is where the original D10 transaction now lives.
        ["T-100", "2026-01-10", "Customs clearing", 120.00, "debit", "DOC-100"],
        ["T-101", "2026-01-10", "Customs clearing accrual", 120.00, "credit", "DOC-101"],
        ["T-102", "2026-01-11", "Handling", 90.00, "debit", "DOC-102"],
        ["T-103", "2026-01-11", "Handling accrual", 90.00, "credit", "DOC-103"],
        # Paired ticket P-200: the debit side was accepted earlier, at 300.
        ["T-200", "2026-01-12", "Storage", 310.00, "debit", "DOC-200"],
        ["T-201", "2026-01-12", "Storage accrual", 300.00, "credit", "DOC-201"],
        # Paired ticket P-300: the credit side no longer carries the old value.
        ["T-300", "2026-01-13", "Inspection", 400.00, "debit", "DOC-300"],
        ["T-301", "2026-01-13", "Inspection accrual", 405.00, "credit", "DOC-301"],
        # A candidate used by the missing-page case.
        ["T-500", "2026-01-14", "Terminal fee", 500.00, "debit", "DOC-500"],
        ["T-501", "2026-01-14", "Terminal fee accrual", 500.00, "credit", "DOC-501"],
        # Ordinary uncorrected rows.
        ["T-600", "2026-01-15", "Storage rent", 70.00, "debit", "DOC-600"],
        ["T-601", "2026-01-15", "Storage rent accrual", 70.00, "credit", "DOC-601"],
    ]
    main = xlwt.Workbook()
    _write_sheet(main, "JOURNAL", main_rows)
    main.save(os.path.join(SAMPLES, "ledger_main.xls"))

    alt_rows = [
        ["T-001", "2026-01-02", "Opening balance", 100.00, "debit", "DOC-001A"],
        # Same transaction number and old value on the same-named page.
        ["T-100", "2026-01-10", "Customs clearing (duplicate page)", 120.00, "debit", "DOC-100A"],
        ["T-200", "2026-01-12", "Storage duplicate", 310.00, "debit", "DOC-200A"],
        ["T-300", "2026-01-13", "Inspection duplicate", 400.00, "debit", "DOC-300A"],
    ]
    alt = xlwt.Workbook()
    _write_sheet(alt, "JOURNAL", alt_rows)
    alt.save(os.path.join(SAMPLES, "ledger_alt.xls"))

    errata = """\
# errata_id | page | sheet | cell | txn | old | new | side | pair | document | approval | ticket
ERR-100 | MAIN | JOURNAL | D10 | T-100 | 120.00 | 150.00 | debit | P-100 | DOC-100 | A-100 | TICK-100
ERR-102 | JOURNAL | JOURNAL | D10 | T-100 | 120.00 | 150.00 | debit | P-102 | DOC-100 | A-102 | TICK-102
ERR-200 | MAIN | JOURNAL | D15 | T-200 | 310.00 | 340.00 | debit | P-200 | DOC-200 | A-200 | TICK-200
ERR-201 | MAIN | JOURNAL | D16 | T-201 | 300.00 | 340.00 | credit | P-200 | DOC-201 | A-200 | TICK-200
ERR-300 | MAIN | JOURNAL | D17 | T-300 | 400.00 | 430.00 | debit | P-300 | DOC-300 | A-300 | TICK-300
ERR-301 | MAIN | JOURNAL | D18 | T-301 | 400.00 | 430.00 | credit | P-300 | DOC-301 | A-300 | TICK-300
ERR-400 | MISSING | JOURNAL | D40 | T-500 | 500.00 | 550.00 | debit | P-400 | DOC-500 | A-400 | TICK-400
ERR-500 | MAIN | JOURNAL | D12 | T-102 | 90.00 | 99.00 | debit | P-500 | DOC-102 | A-500 | TICK-500
"""
    with open(os.path.join(SAMPLES, "errata.txt"), "w", encoding="utf-8") as handle:
        handle.write(errata)

    secret = "gsb-demo-permit-secret"
    permits = [
        {
            "permit_id": "PM-100",
            "page_id": "MAIN",
            "sheet": "JOURNAL",
            "from_cell": "D10",
            "to_cell": "D11",
            "txn": "T-100",
            "document": "DOC-100",
            "amount": "120.00",
            "scope": ["TICK-100", "P-100", "ERR-100"],
            "signed_by": "gsb-ledger-control",
            "signed_at": "2026-12-01T09:00:00+00:00",
        }
    ]
    permits[0]["signature"] = _permit_signature(permits[0], secret)
    with open(os.path.join(SAMPLES, "permits.json"), "w", encoding="utf-8") as handle:
        json.dump(permits, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")

    approvals = [
        {
            "approval_id": "A-200",
            "approval_key": "A-200",
            "ticket_id": "TICK-200",
            "pair_id": "P-200",
            "side": "debit",
            "amount": "300.00",
            "document": "DOC-200",
            "status": "processed",
            "processed_at": "2026-12-02T10:00:00+00:00",
        }
    ]
    with open(os.path.join(SAMPLES, "approvals.json"), "w", encoding="utf-8") as handle:
        json.dump(approvals, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")

    origins = {
        "cells": [
            {
                "page_id": "MAIN",
                "sheet": "JOURNAL",
                "cell": "D10",
                "txn": "T-100",
                "document": "DOC-100",
                "amount": "120.00",
            },
            {
                "page_id": "MAIN",
                "sheet": "JOURNAL",
                "cell": "D20",
                "txn": "T-200",
                "document": "DOC-200",
                "amount": "310.00",
            },
            {
                "page_id": "MAIN",
                "sheet": "JOURNAL",
                "cell": "D21",
                "txn": "T-201",
                "document": "DOC-201",
                "amount": "300.00",
            },
            {
                "page_id": "MAIN",
                "sheet": "JOURNAL",
                "cell": "D2",
                "txn": "T-001",
                "document": "DOC-001",
                "amount": "100.00",
            },
        ]
    }
    with open(os.path.join(SAMPLES, "origins.json"), "w", encoding="utf-8") as handle:
        json.dump(origins, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")

    with open(os.path.join(SAMPLES, "permit_secret.txt"), "w", encoding="utf-8") as handle:
        handle.write(secret + "\n")

    print("fixtures written to %s" % SAMPLES)


if __name__ == "__main__":
    build()
