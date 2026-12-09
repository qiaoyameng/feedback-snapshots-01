"""End-to-end migration entry point.

Reopens every incoming document under its own actual layout version, applies
the signed instructions idempotently, and writes the audited fact tables.

    python -m settlement_migration.run_migration
"""

import os

from .build_fixtures import (
    INCOMING,
    LEGACY_DOC,
    NEW_DOC,
    TRANSITION_DOC,
)
from .engine import migrate
from .ledger_io import load_signing_events
from .parser import parse_xls

HERE = os.path.dirname(os.path.abspath(__file__))
OUTPUT = os.path.join(HERE, "output")

DOCUMENT_REGISTRY = [
    (LEGACY_DOC, "legacy_settlement.xls"),
    (TRANSITION_DOC, "transition_mixed.xls"),
    (NEW_DOC, "new_settlement.xls"),
]


def run(incoming_dir=INCOMING, output_dir=OUTPUT):
    parsed_sheets = []
    for doc_id, filename in DOCUMENT_REGISTRY:
        parsed_sheets.extend(
            parse_xls(doc_id, os.path.join(incoming_dir, filename))
        )
    events = load_signing_events(
        os.path.join(incoming_dir, "signing_events.csv")
    )
    return migrate(parsed_sheets, events, output_dir)

if __name__ == "__main__":
    result = run()
    print(f"facts:       {len(result.facts)}")
    print(f"duplicates:  {len(result.duplicates)}")
    print(f"quarantine:  {len(result.quarantine)}")
    print(f"sections:    {len(result.subtotals)}")
    print(f"reopens:     {len(result.reopens)}")
    print(f"output dir:  {OUTPUT}")
