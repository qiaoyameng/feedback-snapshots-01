"""SQLite schema for the settlement acceptance world.

The regression runs against a real SQLite database file opened through the
``databases`` async layer (``sqlite+aiosqlite``).  The schema mirrors the
business vocabulary of the acceptance brief: signed details, per-window
sign-offs (confirmations), claim ledger and source-connection probes.
"""

from __future__ import annotations

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS groups (
    group_id TEXT PRIMARY KEY,
    window_id TEXT NOT NULL,
    label TEXT NOT NULL,
    scenario TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS details (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id TEXT NOT NULL REFERENCES groups(group_id),
    window_id TEXT NOT NULL,
    amount INTEGER,
    signed INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_details_group_id ON details(group_id, id);
CREATE INDEX IF NOT EXISTS idx_details_window_id ON details(window_id, id);

CREATE TABLE IF NOT EXISTS signoffs (
    batch_id TEXT NOT NULL,
    window_id TEXT NOT NULL,
    group_id TEXT NOT NULL,
    signed_count INTEGER NOT NULL,
    amount_total INTEGER,
    amount_known INTEGER NOT NULL,
    has_null_amount INTEGER NOT NULL DEFAULT 0,
    receipt_id TEXT NOT NULL,
    confirmed_at TEXT NOT NULL,
    PRIMARY KEY (batch_id, window_id)
);

CREATE TABLE IF NOT EXISTS claims (
    claim_key TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    receipt_id TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS source_probes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL,
    probed_at TEXT NOT NULL,
    select_one INTEGER NOT NULL,
    sqlite_version TEXT NOT NULL,
    status TEXT NOT NULL
);
"""

GROUP_A = "A"
GROUP_B = "B"
GROUP_C = "C"
GROUP_ALIAS_SCALAR = "DA"
GROUP_ALIAS_MULTI = "DM"
GROUP_EMPTY = "PE"
GROUP_PAGES = "PG"

SMALL_GROUPS = [
    (GROUP_A, "WA", "scenario A: signed amount is explicit zero", "scenario_a_zero"),
    (GROUP_B, "WB", "scenario B: one amount NULL detail", "scenario_b_null"),
    (GROUP_C, "WC", "scenario C: no detail rows, aggregate count zero", "scenario_c_empty"),
    (GROUP_ALIAS_SCALAR, "WDA", "dual exit alias: scalar group legal zero", "alias_scalar_zero"),
    (GROUP_ALIAS_MULTI, "WDM", "dual exit alias: multi-column group", "alias_multi_columns"),
    (GROUP_EMPTY, "WPE", "old scalar empty group", "empty_group"),
    (GROUP_PAGES, "WPG", "cross-version paged report", "cross_version_pages"),
]

SMALL_DETAILS = [
    # group_id, window_id, amount
    (GROUP_A, "WA", 0),
    (GROUP_B, "WB", None),
    (GROUP_ALIAS_SCALAR, "WDA", 0),
    (GROUP_ALIAS_MULTI, "WDM", None),
    (GROUP_ALIAS_MULTI, "WDM", 5),
    (GROUP_PAGES, "WPG", 1),
    (GROUP_PAGES, "WPG", 2),
    (GROUP_PAGES, "WPG", 3),
]

LEGACY_BATCH_ID = "BATCH-LEGACY-001"
LEGACY_WINDOW_ID = "WL1"
LEGACY_GROUP_ID = "GL1"
LEGACY_SIGNOFF = {
    "batch_id": LEGACY_BATCH_ID,
    "window_id": LEGACY_WINDOW_ID,
    "group_id": LEGACY_GROUP_ID,
    "signed_count": 7,
    "amount_total": 30,
    "amount_known": 1,
    "has_null_amount": 0,
    "receipt_id": "rcpt_legacy_old_confirmation",
    "confirmed_at": "2026-12-01T08:00:00+00:00",
}

BATCH_ID = "BATCH-100K-001"


def batch_window_specs() -> list[dict[str, object]]:
    """The exact 100,000-row segmented batch layout.

    Eight ordinary windows of 10,000 rows (80,000), one 19,999-row window
    containing exactly one NULL amount (NULL excluded from the total but the
    row still counts as received), and one window holding a single amount-0
    row (legal zero, one aggregate row).
    """
    specs: list[dict[str, object]] = []
    for index in range(8):
        specs.append(
            {
                "window_id": f"BW{index:02d}",
                "group_id": f"G{index:02d}",
                "row_count": 10_000,
                "kind": "normal",
                "window_index": index,
            }
        )
    specs.append(
        {
            "window_id": "BW_NULL",
            "group_id": "GNULL",
            "row_count": 19_999,
            "kind": "null_one",
            "window_index": 8,
        }
    )
    specs.append(
        {
            "window_id": "BW_ZERO",
            "group_id": "GZERO",
            "row_count": 1,
            "kind": "zero_one",
            "window_index": 9,
        }
    )
    return specs


def normal_amount(index: int, window_index: int) -> int:
    return (index * 13 + window_index * 7 + 1) % 97 + 1
