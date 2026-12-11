"""SQLite schema：事件、班窗口径、更正单、补签、冻结报表、待核、审计。"""

from __future__ import annotations

SCHEMA_VERSION = "1"

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS stations (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    tz_hint TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    station_code TEXT NOT NULL REFERENCES stations(code),
    event_no TEXT NOT NULL,
    qty INTEGER NOT NULL CHECK (qty >= 0),
    wall_time TEXT NOT NULL,
    offset_minutes INTEGER,
    utc_epoch INTEGER,
    utc_iso TEXT,
    status TEXT NOT NULL DEFAULT 'CONFIRMED'
        CHECK (status IN ('CONFIRMED', 'PENDING')),
    note TEXT NOT NULL DEFAULT '',
    created_stage TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS event_history (
    history_id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL REFERENCES events(event_id),
    stage TEXT NOT NULL,
    wall_time TEXT NOT NULL,
    offset_minutes INTEGER,
    utc_epoch INTEGER,
    status TEXT NOT NULL,
    changed_at TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS shift_windows (
    window_id TEXT PRIMARY KEY,
    station_code TEXT NOT NULL REFERENCES stations(code),
    shift_no TEXT NOT NULL,
    label TEXT NOT NULL,
    start_epoch INTEGER NOT NULL,
    end_epoch INTEGER NOT NULL,
    basis TEXT NOT NULL CHECK (basis IN ('BASE', 'CORRECTED')),
    correction_id TEXT,
    created_run TEXT NOT NULL,
    CHECK (start_epoch < end_epoch)
);

CREATE TABLE IF NOT EXISTS calibers (
    caliber_id TEXT PRIMARY KEY,
    code TEXT NOT NULL,
    title TEXT NOT NULL,
    business_day TEXT NOT NULL,
    created_run TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS caliber_windows (
    caliber_id TEXT NOT NULL REFERENCES calibers(caliber_id),
    window_id TEXT NOT NULL REFERENCES shift_windows(window_id),
    PRIMARY KEY (caliber_id, window_id)
);

CREATE TABLE IF NOT EXISTS corrections (
    correction_id TEXT PRIMARY KEY,
    station_code TEXT NOT NULL REFERENCES stations(code),
    business_day TEXT NOT NULL,
    order_ref TEXT NOT NULL,
    scope TEXT NOT NULL,
    new_end_epoch INTEGER NOT NULL,
    new_end_display TEXT NOT NULL,
    issued_at TEXT NOT NULL,
    run_id TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS signoffs (
    signoff_id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL REFERENCES events(event_id),
    signer TEXT NOT NULL,
    signed_at TEXT NOT NULL,
    declared_offset_minutes INTEGER NOT NULL,
    declared_utc_epoch INTEGER NOT NULL,
    run_id TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS review_queue (
    event_id TEXT PRIMARY KEY REFERENCES events(event_id),
    station_code TEXT NOT NULL REFERENCES stations(code),
    reason TEXT NOT NULL,
    candidates_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'OPEN'
        CHECK (status IN ('OPEN', 'RESOLVED')),
    opened_stage TEXT NOT NULL,
    resolved_at TEXT,
    resolved_signoff_id TEXT
);

CREATE TABLE IF NOT EXISTS report_versions (
    report_id TEXT PRIMARY KEY,
    bundle TEXT NOT NULL,
    scope_station TEXT,
    kind TEXT NOT NULL
        CHECK (kind IN ('ISSUED_OLD', 'REVISED_NEW', 'FINAL_CONFIRMED')),
    caliber_id TEXT,
    title TEXT NOT NULL,
    issued_at TEXT NOT NULL,
    source TEXT NOT NULL,
    content_sha256 TEXT NOT NULL DEFAULT '',
    frozen INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS report_lines (
    line_id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id TEXT NOT NULL REFERENCES report_versions(report_id),
    line_no INTEGER NOT NULL,
    station_code TEXT NOT NULL,
    shift_no TEXT NOT NULL,
    shift_label TEXT NOT NULL DEFAULT '',
    event_id TEXT NOT NULL,
    event_no TEXT NOT NULL,
    qty INTEGER NOT NULL CHECK (qty >= 0),
    wall_time TEXT NOT NULL DEFAULT '',
    offset_minutes INTEGER,
    utc_iso TEXT NOT NULL DEFAULT '',
    window_id TEXT,
    basis TEXT NOT NULL DEFAULT 'BASE',
    UNIQUE (report_id, line_no),
    UNIQUE (report_id, event_id)
);

CREATE TABLE IF NOT EXISTS audit_log (
    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_utc TEXT NOT NULL,
    run_id TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    station_code TEXT,
    entity_type TEXT NOT NULL DEFAULT '',
    entity_id TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_events_station_utc
    ON events(station_code, utc_epoch);
CREATE INDEX IF NOT EXISTS idx_windows_station
    ON shift_windows(station_code, start_epoch, end_epoch);
CREATE INDEX IF NOT EXISTS idx_lines_report
    ON report_lines(report_id, line_no);
CREATE INDEX IF NOT EXISTS idx_audit_run
    ON audit_log(run_id, audit_id);
CREATE INDEX IF NOT EXISTS idx_audit_station
    ON audit_log(station_code, audit_id);
CREATE INDEX IF NOT EXISTS idx_history_event
    ON event_history(event_id, history_id);

-- 已发班报永远保有原来明细：报表头与明细只允许插入。
CREATE TRIGGER IF NOT EXISTS trg_report_versions_no_update
BEFORE UPDATE ON report_versions
BEGIN
    SELECT RAISE(ABORT, 'report_versions is frozen: issued reports cannot be updated');
END;

CREATE TRIGGER IF NOT EXISTS trg_report_versions_no_delete
BEFORE DELETE ON report_versions
BEGIN
    SELECT RAISE(ABORT, 'report_versions is frozen: issued reports cannot be deleted');
END;

CREATE TRIGGER IF NOT EXISTS trg_report_lines_no_update
BEFORE UPDATE ON report_lines
BEGIN
    SELECT RAISE(ABORT, 'report_lines are frozen: original details cannot be updated');
END;

CREATE TRIGGER IF NOT EXISTS trg_report_lines_no_delete
BEFORE DELETE ON report_lines
BEGIN
    SELECT RAISE(ABORT, 'report_lines are frozen: original details cannot be deleted');
END;

-- 审计流水只追加，保证“谁在哪个工位做了什么”可复算。
CREATE TRIGGER IF NOT EXISTS trg_audit_no_update
BEFORE UPDATE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log is append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_audit_no_delete
BEFORE DELETE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log is append-only');
END;

-- 既有四列报表的直读视图：列名与 data/legacy_shift_report.csv 完全一致，
-- 数据来自被触发器冻结的 R-AB-OLD 明细，视图本身只读。
CREATE VIEW IF NOT EXISTS v_legacy_shift_report AS
SELECT rl.station_code AS "工位",
       rl.shift_no      AS "原班号",
       rl.event_no      AS "原事件号",
       rl.qty           AS "件数"
FROM report_lines rl
WHERE rl.report_id = 'R-AB-OLD';

CREATE VIEW IF NOT EXISTS v_dst_old_shift_report AS
SELECT rl.station_code AS "工位",
       rl.shift_no      AS "原班号",
       rl.event_no      AS "原事件号",
       rl.qty           AS "件数"
FROM report_lines rl
WHERE rl.report_id = 'R-DST-OLD';
"""
