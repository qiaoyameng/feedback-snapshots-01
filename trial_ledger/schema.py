"""SQLite schema for the trial / formal publication ledger.

The ledger models the workflow described by GSB1109-PERSONAL-63106:

* received area inputs are stored as immutable bundles with line-level detail;
* named trial runs produce per-area candidate outputs and keep a unique run
  identity so equal-named trials never collapse into one another;
* area checks are keyed by the fingerprint of their inputs and are reused;
* sign-offs are the *only* legal source for a formal summary;
* formal releases are append-only editions with an explicit change history;
* every issued artifact keeps a provenance manifest pointing at its inputs.
"""

from __future__ import annotations

SCHEMA_VERSION = "1"

SCHEMA_DDL = """
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Immutable received input bundles (one per cycle + area + receipt).
CREATE TABLE IF NOT EXISTS input_bundle (
    input_id      TEXT PRIMARY KEY,
    cycle_id      TEXT NOT NULL,
    area_code     TEXT NOT NULL,
    source_kind   TEXT NOT NULL DEFAULT 'received'
                  CHECK (source_kind IN ('received', 'manual', 'final', 'legacy')),
    source_ref    TEXT,
    received_at   TEXT NOT NULL,
    payload_hash  TEXT NOT NULL,
    line_count    INTEGER NOT NULL CHECK (line_count >= 0),
    total_value   INTEGER NOT NULL,
    note          TEXT,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS input_line (
    input_id     TEXT NOT NULL
                 REFERENCES input_bundle(input_id) ON DELETE CASCADE,
    line_no      INTEGER NOT NULL,
    segment_ref  TEXT,
    metric       TEXT,
    amount       INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    PRIMARY KEY (input_id, line_no)
);

CREATE INDEX IF NOT EXISTS idx_input_bundle_cycle_area
    ON input_bundle(cycle_id, area_code);

-- Trial runs. `name` is a human label and may repeat; `run_id` is the
-- globally unique identity used by readers to tell equal-named trials apart.
CREATE TABLE IF NOT EXISTS trial_run (
    run_id      TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    cycle_id    TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'running'
                CHECK (status IN ('running', 'completed', 'exited', 'failed')),
    pid         INTEGER,
    note        TEXT,
    created_at  TEXT NOT NULL,
    finished_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_trial_run_name
    ON trial_run(name, created_at);
CREATE INDEX IF NOT EXISTS idx_trial_run_cycle
    ON trial_run(cycle_id, created_at);

-- One candidate output per trial run and area. Trial values are never
-- confirmation data and never feed the formal publication.
CREATE TABLE IF NOT EXISTS trial_result (
    run_id         TEXT NOT NULL
                   REFERENCES trial_run(run_id) ON DELETE CASCADE,
    area_code      TEXT NOT NULL,
    input_id       TEXT
                   REFERENCES input_bundle(input_id),
    input_hash     TEXT NOT NULL,
    value          INTEGER NOT NULL,
    state          TEXT NOT NULL DEFAULT 'computed'
                   CHECK (state IN ('computed', 'checked')),
    coverage_lines INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT NOT NULL,
    PRIMARY KEY (run_id, area_code)
);

CREATE INDEX IF NOT EXISTS idx_trial_result_area
    ON trial_result(area_code, input_hash);

-- Reusable area verification results, keyed by the exact input fingerprint.
CREATE TABLE IF NOT EXISTS area_check (
    check_id        TEXT PRIMARY KEY,
    cycle_id        TEXT NOT NULL,
    area_code       TEXT NOT NULL,
    input_hash      TEXT NOT NULL,
    input_id        TEXT NOT NULL
                    REFERENCES input_bundle(input_id),
    run_id          TEXT
                    REFERENCES trial_run(run_id),
    status          TEXT NOT NULL DEFAULT 'verified'
                    CHECK (status IN ('verified', 'rejected')),
    coverage_lines  INTEGER NOT NULL,
    result_value    INTEGER NOT NULL,
    checker         TEXT NOT NULL,
    checked_at      TEXT NOT NULL,
    detail_json     TEXT,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (area_code, input_hash)
);

-- Sign-offs: the sole authoritative input to formal summaries.
CREATE TABLE IF NOT EXISTS signoff (
    signoff_id   TEXT PRIMARY KEY,
    cycle_id     TEXT NOT NULL,
    area_code    TEXT NOT NULL,
    value        INTEGER NOT NULL,
    input_id     TEXT NOT NULL
                 REFERENCES input_bundle(input_id),
    input_hash   TEXT NOT NULL,
    document_no  TEXT UNIQUE,
    signed_by    TEXT NOT NULL,
    signed_at    TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'signed'
                 CHECK (status IN ('signed', 'withdrawn')),
    note         TEXT,
    created_at   TEXT NOT NULL
);

-- At most one active sign-off per cycle and area.
CREATE UNIQUE INDEX IF NOT EXISTS ux_signoff_active
    ON signoff(cycle_id, area_code) WHERE status = 'signed';
CREATE INDEX IF NOT EXISTS idx_signoff_cycle
    ON signoff(cycle_id);

-- Append-only formal publication editions (the "正式刊物").
CREATE TABLE IF NOT EXISTS formal_release (
    release_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    edition          INTEGER NOT NULL UNIQUE,
    cycle_id         TEXT NOT NULL,
    total            INTEGER NOT NULL,
    source_hash      TEXT NOT NULL,
    idempotency_key  TEXT NOT NULL UNIQUE,
    status           TEXT NOT NULL DEFAULT 'published'
                     CHECK (status IN ('published', 'superseded')),
    published_at     TEXT NOT NULL,
    published_by     TEXT NOT NULL,
    summary_json     TEXT NOT NULL,
    note             TEXT
);

-- Explicit release-to-release change events. Reopening and re-running
-- recovery must never add a second 6 -> 8 transition.
CREATE TABLE IF NOT EXISTS formal_change (
    change_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    from_release_id   INTEGER
                      REFERENCES formal_release(release_id),
    to_release_id     INTEGER NOT NULL
                      REFERENCES formal_release(release_id),
    from_total        INTEGER,
    to_total          INTEGER NOT NULL,
    change_kind       TEXT NOT NULL
                      CHECK (change_kind IN ('seed', 'initial', 'transition')),
    cycle_id          TEXT NOT NULL,
    occurred_at       TEXT NOT NULL,
    idempotency_key   TEXT NOT NULL UNIQUE
);

-- Registry of the two kinds of actual issued artifacts whose inputs must be
-- traceable: trial outputs and formal publications.
CREATE TABLE IF NOT EXISTS artifact (
    artifact_id      TEXT PRIMARY KEY,
    artifact_kind    TEXT NOT NULL
                     CHECK (artifact_kind IN ('trial_output', 'formal_publication')),
    ref_type         TEXT NOT NULL,
    ref_id           TEXT NOT NULL,
    name             TEXT,
    value            INTEGER,
    cycle_id         TEXT,
    created_at       TEXT NOT NULL,
    provenance_json  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_artifact_kind_cycle
    ON artifact(artifact_kind, cycle_id);

-- Audit trail for workflow actions, blocked formal jobs and recoveries.
CREATE TABLE IF NOT EXISTS operation_log (
    op_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    op_kind      TEXT NOT NULL,
    cycle_id     TEXT,
    ref_type     TEXT,
    ref_id       TEXT,
    result       TEXT NOT NULL,
    detail_json  TEXT,
    occurred_at  TEXT NOT NULL,
    pid          INTEGER
);

CREATE INDEX IF NOT EXISTS idx_operation_log_kind
    ON operation_log(op_kind, occurred_at);
CREATE INDEX IF NOT EXISTS idx_operation_log_cycle
    ON operation_log(cycle_id);
"""
