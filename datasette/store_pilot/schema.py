"""Schema and stable vocabulary for the store-pilot analysis database."""

# Reason codes used when a pair cannot take part in a version/window analysis.
REASON_STORE_RESULT_LATE = "STORE_RESULT_LATE"
REASON_STORE_RESULT_PENDING = "STORE_RESULT_PENDING"
REASON_STORE_RESULT_MISSING = "STORE_RESULT_MISSING"
REASON_OBSERVATIONS_EMPTY = "STORE_OBSERVATIONS_EMPTY"
REASON_ASSIGNMENT_INVALID = "PAIR_ASSIGNMENT_INVALID"
REASON_ACTUAL_ARM_MISSING = "ACTUAL_ARM_MISSING"

REASON_LABELS_ZH = {
    REASON_STORE_RESULT_LATE: "门店结果迟到：签署时间晚于该版本批准截止时间",
    REASON_STORE_RESULT_PENDING: "门店结果尚未签署",
    REASON_STORE_RESULT_MISSING: "缺少该门店该观察窗的签署结果",
    REASON_OBSERVATIONS_EMPTY: "该门店该观察窗没有观测行",
    REASON_ASSIGNMENT_INVALID: "配对的原分组分配不合法（缺少或重复组别）",
    REASON_ACTUAL_ARM_MISSING: "实际执行分组缺失或两只门店落在同一组",
}

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS pilot_versions (
    version_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    status TEXT NOT NULL,
    approved_at TEXT NOT NULL,
    as_of TEXT NOT NULL,
    is_current INTEGER NOT NULL DEFAULT 0,
    description TEXT
);

CREATE TABLE IF NOT EXISTS pilot_districts (
    district_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    city TEXT
);

CREATE TABLE IF NOT EXISTS pilot_stores (
    store_id TEXT PRIMARY KEY,
    district_id TEXT NOT NULL REFERENCES pilot_districts(district_id),
    name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pilot_windows (
    window_id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL
);

-- One lottery ticket is the randomization unit. Several matched pairs in the
-- same business district may share a single ticket and therefore move together.
CREATE TABLE IF NOT EXISTS pilot_tickets (
    ticket_id TEXT PRIMARY KEY,
    district_id TEXT NOT NULL REFERENCES pilot_districts(district_id),
    drawn_at TEXT,
    unit_kind TEXT NOT NULL DEFAULT 'ticket_joint_flip',
    note TEXT
);

-- Legal allocations registered for a ticket, together with their original
-- chances (probability). assignment_json maps pair_id -> 'A' or 'B', where A/B
-- are the two structural slots (side_a_store / side_b_store) of the pair.
CREATE TABLE IF NOT EXISTS pilot_ticket_allocations (
    allocation_id TEXT PRIMARY KEY,
    ticket_id TEXT NOT NULL REFERENCES pilot_tickets(ticket_id),
    alloc_index INTEGER NOT NULL,
    probability REAL NOT NULL DEFAULT 0.5,
    assignment_json TEXT NOT NULL,
    is_observed INTEGER NOT NULL DEFAULT 0,
    UNIQUE (ticket_id, alloc_index)
);

CREATE TABLE IF NOT EXISTS pilot_pairs (
    pair_id TEXT PRIMARY KEY,
    district_id TEXT NOT NULL REFERENCES pilot_districts(district_id),
    ticket_id TEXT NOT NULL REFERENCES pilot_tickets(ticket_id),
    side_a_store TEXT NOT NULL REFERENCES pilot_stores(store_id),
    side_b_store TEXT NOT NULL REFERENCES pilot_stores(store_id),
    label TEXT,
    UNIQUE (side_a_store, side_b_store)
);

-- Original random grouping, snapshotted per trial version so an old approved
-- version can be reopened with the design as it was then.
CREATE TABLE IF NOT EXISTS pilot_original_assignments (
    version_id TEXT NOT NULL REFERENCES pilot_versions(version_id),
    pair_id TEXT NOT NULL REFERENCES pilot_pairs(pair_id),
    store_id TEXT NOT NULL REFERENCES pilot_stores(store_id),
    arm TEXT NOT NULL CHECK (arm IN ('treatment', 'control')),
    ticket_id TEXT NOT NULL REFERENCES pilot_tickets(ticket_id),
    allocation_id TEXT REFERENCES pilot_ticket_allocations(allocation_id),
    PRIMARY KEY (version_id, pair_id, store_id)
);

-- What stores actually executed in each window (crossover implementation),
-- kept separate from the original randomized grouping.
CREATE TABLE IF NOT EXISTS pilot_actual_assignments (
    window_id TEXT NOT NULL REFERENCES pilot_windows(window_id),
    pair_id TEXT NOT NULL REFERENCES pilot_pairs(pair_id),
    store_id TEXT NOT NULL REFERENCES pilot_stores(store_id),
    actual_arm TEXT NOT NULL CHECK (actual_arm IN ('treatment', 'control')),
    crossed_over INTEGER NOT NULL DEFAULT 0,
    note TEXT,
    PRIMARY KEY (window_id, pair_id, store_id)
);

-- Signing timeline for store-window results. A version only sees signed
-- results whose signed_at is at or before its as_of cutoff.
CREATE TABLE IF NOT EXISTS pilot_signoffs (
    window_id TEXT NOT NULL REFERENCES pilot_windows(window_id),
    store_id TEXT NOT NULL REFERENCES pilot_stores(store_id),
    signed_at TEXT,
    signer TEXT,
    state TEXT NOT NULL DEFAULT 'signed' CHECK (state IN ('signed', 'pending')),
    note TEXT,
    PRIMARY KEY (window_id, store_id)
);

-- Raw observation rows (the 120k-row scale table for incremental updates).
CREATE TABLE IF NOT EXISTS pilot_observations (
    obs_id INTEGER PRIMARY KEY AUTOINCREMENT,
    window_id TEXT NOT NULL,
    district_id TEXT NOT NULL,
    pair_id TEXT NOT NULL,
    store_id TEXT NOT NULL,
    observed_at TEXT,
    passed INTEGER NOT NULL CHECK (passed IN (0, 1))
);

CREATE INDEX IF NOT EXISTS idx_pilot_obs_district_window
    ON pilot_observations(district_id, window_id);
CREATE INDEX IF NOT EXISTS idx_pilot_obs_window_store
    ON pilot_observations(window_id, store_id);
CREATE INDEX IF NOT EXISTS idx_pilot_obs_pair_window
    ON pilot_observations(pair_id, window_id);

-- Materialized per store/window aggregates, maintained by the streaming
-- incremental update path (SQL-side GROUP BY, only touched districts refresh).
CREATE TABLE IF NOT EXISTS pilot_store_window_agg (
    window_id TEXT NOT NULL,
    store_id TEXT NOT NULL,
    district_id TEXT NOT NULL,
    pair_id TEXT NOT NULL,
    n_obs INTEGER NOT NULL,
    n_passed INTEGER NOT NULL,
    pass_rate REAL NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (window_id, store_id)
);

-- Persisted main-result runs so Datasette table browsing can see the exact
-- ticket-checked probability and participation counts without calling the API.
CREATE TABLE IF NOT EXISTS pilot_analysis_runs (
    run_id TEXT PRIMARY KEY,
    version_id TEXT NOT NULL,
    window_id TEXT NOT NULL,
    computed_at TEXT NOT NULL,
    pairs_total INTEGER NOT NULL,
    pairs_participating INTEGER NOT NULL,
    pairs_excluded INTEGER NOT NULL,
    tickets_in_scope INTEGER NOT NULL,
    observed_statistic REAL,
    p_value_two_sided REAL,
    allocation_count INTEGER,
    extreme_allocation_count INTEGER,
    legacy_independent_p REAL,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pilot_pair_results (
    version_id TEXT NOT NULL,
    window_id TEXT NOT NULL,
    pair_id TEXT NOT NULL,
    district_id TEXT,
    district_name TEXT,
    ticket_id TEXT,
    included INTEGER NOT NULL,
    reason_code TEXT,
    reason TEXT,
    treatment_store_id TEXT,
    control_store_id TEXT,
    treatment_pass_rate REAL,
    control_pass_rate REAL,
    pair_diff REAL,
    actual_treatment_store_id TEXT,
    actual_control_store_id TEXT,
    actual_pair_diff REAL,
    PRIMARY KEY (version_id, window_id, pair_id)
);

CREATE VIEW IF NOT EXISTS v_pilot_ticket_registry AS
SELECT
    t.ticket_id,
    d.name AS district_name,
    t.drawn_at,
    t.unit_kind,
    a.allocation_id,
    a.alloc_index,
    a.probability AS original_chance,
    a.assignment_json,
    a.is_observed AS drawn_allocation
FROM pilot_tickets t
JOIN pilot_districts d ON d.district_id = t.district_id
JOIN pilot_ticket_allocations a ON a.ticket_id = t.ticket_id
ORDER BY t.ticket_id, a.alloc_index;

CREATE VIEW IF NOT EXISTS v_pilot_pair_effective_results AS
SELECT
    r.version_id,
    r.window_id,
    r.pair_id,
    r.district_id,
    r.district_name,
    r.ticket_id,
    r.included,
    r.reason_code,
    r.reason,
    r.treatment_store_id,
    r.control_store_id,
    ROUND(r.treatment_pass_rate, 6) AS treatment_pass_rate,
    ROUND(r.control_pass_rate, 6) AS control_pass_rate,
    ROUND(r.pair_diff, 6) AS pair_diff,
    r.actual_treatment_store_id,
    r.actual_control_store_id,
    ROUND(r.actual_pair_diff, 6) AS actual_pair_diff
FROM pilot_pair_results r
ORDER BY r.version_id, r.window_id, r.pair_id;

CREATE VIEW IF NOT EXISTS v_pilot_incomplete_pairs AS
SELECT
    version_id,
    window_id,
    pair_id,
    district_name,
    ticket_id,
    reason_code,
    reason
FROM pilot_pair_results
WHERE included = 0
ORDER BY version_id, window_id, pair_id;

CREATE VIEW IF NOT EXISTS v_pilot_main_summary AS
SELECT
    version_id,
    window_id,
    pairs_total,
    pairs_participating,
    pairs_excluded,
    tickets_in_scope,
    ROUND(observed_statistic, 6) AS observed_statistic,
    ROUND(p_value_two_sided, 6) AS p_value_two_sided,
    allocation_count,
    extreme_allocation_count,
    ROUND(legacy_independent_p, 6) AS legacy_independent_p,
    computed_at
FROM pilot_analysis_runs
ORDER BY version_id, window_id;
"""
