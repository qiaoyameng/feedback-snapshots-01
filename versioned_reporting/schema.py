"""Schema for the versioned warehouse reporting service.

The schema is deliberately explicit SQL: the guarantees in this task are about
what a *read* is allowed to see, so the scope boundaries (park id, batch id,
report version id, roster version id) are all first-class indexed columns.

Key model choices
-----------------
``receipt_line``
    The immutable signed quantity. A line points at exactly one batch and has
    either a confirmed (``park_id``, ``warehouse_id``) attribution or a pending
    candidate attribution. ``status`` is ``assigned`` or ``pending``.

``receipt_tag``
    Tags are a separate source of truth. They are never joined into reports;
    a report line stores a JSON snapshot of tag codes. Two tags matching one
    receipt therefore cannot duplicate its quantity.

``roster_version`` / ``roster_member``
    Immutable snapshots of which sub-warehouses were active for a park at a
    point in time. A deactivated warehouse stays in old roster versions.

``report_version``
    An immutable, publishable snapshot. ``status`` is ``draft`` while staging
    and ``published`` afterwards. Only ``published`` rows are queried by the
    report API. ``scope_key`` identifies the series (a park code, or
    ``unattributed`` for the standalone receipt).

``report_line``
    One receipt line's signed quantity plus a *snapshot* of its warehouse code
    and attribution inside a report version. Old versions remain readable even
    after the source attribution changes.

``report_emission``
    Audit of which published version was handed to which consumer, when, and
    with which query scope / receipt-time window.

``clarification``
    One-to-one with ``receipt_line``; the unique constraint enforces that a
    pending receipt can be clarified at most once.
"""

from __future__ import annotations

import sqlite3

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS park (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    code            TEXT NOT NULL UNIQUE,
    display_name    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sub_warehouse (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    park_id         INTEGER NOT NULL REFERENCES park(id),
    code            TEXT NOT NULL,
    display_name    TEXT NOT NULL,
    UNIQUE (park_id, code)
);

CREATE TABLE IF NOT EXISTS delivery_batch (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    code            TEXT NOT NULL UNIQUE,
    label           TEXT NOT NULL,
    park_id         INTEGER REFERENCES park(id),
    declared_qty    INTEGER NOT NULL,
    supplied_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS roster_version (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    park_id         INTEGER NOT NULL REFERENCES park(id),
    number          INTEGER NOT NULL,
    reason          TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    UNIQUE (park_id, number)
);

CREATE TABLE IF NOT EXISTS roster_member (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    roster_id       INTEGER NOT NULL REFERENCES roster_version(id),
    warehouse_id    INTEGER NOT NULL REFERENCES sub_warehouse(id),
    active          INTEGER NOT NULL CHECK (active IN (0, 1)),
    UNIQUE (roster_id, warehouse_id)
);

CREATE TABLE IF NOT EXISTS receipt_line (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id            INTEGER NOT NULL REFERENCES delivery_batch(id),
    park_id             INTEGER REFERENCES park(id),
    candidate_park_id   INTEGER REFERENCES park(id),
    warehouse_id        INTEGER REFERENCES sub_warehouse(id),
    candidate_warehouse_id INTEGER REFERENCES sub_warehouse(id),
    quantity            INTEGER NOT NULL CHECK (quantity >= 0),
    received_at         TEXT NOT NULL,
    status              TEXT NOT NULL CHECK (status IN ('assigned', 'pending')),
    source_ref          TEXT NOT NULL,
    note                TEXT
);

CREATE INDEX IF NOT EXISTS ix_receipt_park_batch
    ON receipt_line (park_id, batch_id);
CREATE INDEX IF NOT EXISTS ix_receipt_candidate_batch
    ON receipt_line (candidate_park_id, batch_id);
CREATE INDEX IF NOT EXISTS ix_receipt_received
    ON receipt_line (received_at);
CREATE INDEX IF NOT EXISTS ix_receipt_status
    ON receipt_line (status);

CREATE TABLE IF NOT EXISTS receipt_tag (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_id  INTEGER NOT NULL REFERENCES receipt_line(id),
    code        TEXT NOT NULL,
    source      TEXT NOT NULL,
    UNIQUE (receipt_id, code)
);

CREATE TABLE IF NOT EXISTS report_version (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_key       TEXT NOT NULL,
    kind            TEXT NOT NULL CHECK (kind IN ('park', 'unattributed')),
    park_id         INTEGER REFERENCES park(id),
    number          INTEGER NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('draft', 'published')),
    roster_id       INTEGER REFERENCES roster_version(id),
    total_quantity  INTEGER NOT NULL,
    query_scope     TEXT NOT NULL,
    received_from   TEXT,
    received_to     TEXT,
    created_at      TEXT NOT NULL,
    published_at    TEXT,
    note            TEXT,
    UNIQUE (scope_key, number)
);

CREATE INDEX IF NOT EXISTS ix_report_scope_status
    ON report_version (scope_key, status, number);
CREATE INDEX IF NOT EXISTS ix_report_park_status
    ON report_version (park_id, status, number);

CREATE TABLE IF NOT EXISTS report_line (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    version_id      INTEGER NOT NULL REFERENCES report_version(id),
    receipt_id      INTEGER NOT NULL REFERENCES receipt_line(id),
    warehouse_id    INTEGER REFERENCES sub_warehouse(id),
    warehouse_code  TEXT,
    source_warehouse_code TEXT,
    attribution     TEXT NOT NULL CHECK (attribution IN ('assigned', 'pending')),
    batch_code      TEXT NOT NULL,
    quantity        INTEGER NOT NULL,
    received_at     TEXT NOT NULL,
    tag_codes       TEXT NOT NULL,
    sort_key        TEXT NOT NULL,
    UNIQUE (version_id, receipt_id)
);

CREATE INDEX IF NOT EXISTS ix_report_line_paging
    ON report_line (version_id, sort_key, id);

CREATE TABLE IF NOT EXISTS scope_pointer (
    scope_key           TEXT PRIMARY KEY,
    current_version_id  INTEGER REFERENCES report_version(id),
    updated_at          TEXT NOT NULL,
    note                TEXT
);

CREATE TABLE IF NOT EXISTS report_emission (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    version_id      INTEGER NOT NULL REFERENCES report_version(id),
    park_id         INTEGER REFERENCES park(id),
    issued_at       TEXT NOT NULL,
    issued_by       TEXT NOT NULL,
    purpose         TEXT NOT NULL,
    query_scope     TEXT NOT NULL,
    received_from   TEXT,
    received_to     TEXT
);

CREATE TABLE IF NOT EXISTS clarification (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_id          INTEGER NOT NULL UNIQUE REFERENCES receipt_line(id),
    park_id             INTEGER NOT NULL REFERENCES park(id),
    warehouse_id        INTEGER NOT NULL REFERENCES sub_warehouse(id),
    applied_version_id  INTEGER REFERENCES report_version(id),
    applied_at          TEXT NOT NULL,
    applied_by          TEXT NOT NULL,
    note                TEXT
);
"""


def create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()
