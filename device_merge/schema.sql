-- Local, reproducible schema for the device-number consolidation exercise.
-- All timestamps are ISO-8601 UTC strings with a trailing Z so they sort
-- lexicographically and can be replayed by --as-of without timezone ambiguity.

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS device (
    id INTEGER PRIMARY KEY,
    device_no TEXT NOT NULL,
    display_name TEXT NOT NULL,
    plant_code TEXT NOT NULL,
    source_system TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'merged')),
    merged_into_id INTEGER REFERENCES device(id),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS merge_candidate (
    id INTEGER PRIMARY KEY,
    group_code TEXT NOT NULL UNIQUE,
    device_a_id INTEGER NOT NULL REFERENCES device(id),
    device_b_id INTEGER REFERENCES device(id),
    mapping_id INTEGER,
    relation_hint TEXT NOT NULL,
    note TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS signed_confirmation (
    id INTEGER PRIMARY KEY,
    group_code TEXT NOT NULL UNIQUE,
    canonical_device_id INTEGER NOT NULL REFERENCES device(id),
    retired_device_id INTEGER NOT NULL REFERENCES device(id),
    document_no TEXT NOT NULL UNIQUE,
    signed_by TEXT NOT NULL,
    signed_at TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (decision IN ('same_device', 'not_same_device'))
);

CREATE TABLE IF NOT EXISTS device_mapping (
    id INTEGER PRIMARY KEY,
    group_code TEXT NOT NULL,
    source_system TEXT NOT NULL,
    source_device_no TEXT NOT NULL,
    target_system TEXT NOT NULL,
    target_device_no TEXT,
    plant_code TEXT NOT NULL,
    note TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS maintenance (
    id INTEGER PRIMARY KEY,
    business_ref TEXT NOT NULL UNIQUE,
    device_id INTEGER NOT NULL REFERENCES device(id),
    period_start TEXT NOT NULL,
    period_end TEXT NOT NULL,
    summary TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS inspection (
    id INTEGER PRIMARY KEY,
    business_ref TEXT NOT NULL UNIQUE,
    device_id INTEGER NOT NULL REFERENCES device(id),
    period_start TEXT NOT NULL,
    period_end TEXT NOT NULL,
    result TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS acceptance (
    id INTEGER PRIMARY KEY,
    business_ref TEXT NOT NULL UNIQUE,
    device_id INTEGER NOT NULL REFERENCES device(id),
    period_start TEXT NOT NULL,
    period_end TEXT NOT NULL,
    result TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'superseded')),
    superseded_by INTEGER REFERENCES acceptance(id),
    superseded_at TEXT,
    superseded_by_batch_id INTEGER
);

-- Only one live acceptance can occupy a device/period slot.  A conflict can
-- therefore be approved only by explicitly retaining one record and marking
-- the other one superseded; the row itself is never deleted.
CREATE UNIQUE INDEX IF NOT EXISTS ux_acceptance_live_slot
    ON acceptance (device_id, period_start, period_end)
    WHERE status = 'active';

CREATE TABLE IF NOT EXISTS reference_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref_type TEXT NOT NULL
        CHECK (ref_type IN ('maintenance', 'inspection', 'acceptance')),
    ref_id INTEGER NOT NULL,
    device_id INTEGER NOT NULL REFERENCES device(id),
    device_no_snapshot TEXT NOT NULL,
    valid_from TEXT NOT NULL,
    valid_to TEXT,
    valid_from_batch_id INTEGER,
    valid_to_batch_id INTEGER,
    UNIQUE (ref_type, ref_id, valid_from)
);

CREATE INDEX IF NOT EXISTS ix_reference_history_slot
    ON reference_history (ref_type, ref_id, valid_from, valid_to);

-- A request is accepted in its own transaction before the merge transaction
-- starts.  If the process dies mid-merge the request remains "accepted" while
-- every domain relation is still on its old, fully committed state.
CREATE TABLE IF NOT EXISTS merge_request (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL UNIQUE,
    group_code TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('accepted', 'applied')),
    submitted_at TEXT NOT NULL,
    approved_by TEXT NOT NULL,
    approval_ref TEXT,
    retain_acceptance_ref TEXT,
    effective_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS merge_batch (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL UNIQUE REFERENCES merge_request(request_id),
    group_code TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('applied', 'failed')),
    approved_by TEXT NOT NULL,
    approved_at TEXT NOT NULL,
    effective_at TEXT NOT NULL,
    approval_ref TEXT,
    retain_acceptance_ref TEXT,
    summary_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_device_no ON device (device_no);
CREATE INDEX IF NOT EXISTS ix_merge_batch_group ON merge_batch (group_code, id);
