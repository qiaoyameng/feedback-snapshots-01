PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS source_receipt (
    receipt_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    product TEXT NOT NULL,
    period TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('measurement', 'manual')),
    value INTEGER NOT NULL,
    issuer TEXT NOT NULL,
    received_at TEXT NOT NULL,
    note TEXT
);

CREATE TABLE IF NOT EXISTS measurement_line (
    receipt_id TEXT NOT NULL
        REFERENCES source_receipt (receipt_id) ON DELETE CASCADE,
    line_no INTEGER NOT NULL,
    metric TEXT NOT NULL,
    amount INTEGER NOT NULL,
    PRIMARY KEY (receipt_id, line_no)
);

CREATE TABLE IF NOT EXISTS manual_ticket (
    receipt_id TEXT PRIMARY KEY
        REFERENCES source_receipt (receipt_id) ON DELETE CASCADE,
    ticket_no TEXT NOT NULL UNIQUE,
    reviewer TEXT NOT NULL,
    reason TEXT NOT NULL,
    approved_value INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS official_confirmation (
    confirmation_id INTEGER PRIMARY KEY AUTOINCREMENT,
    product TEXT NOT NULL,
    period TEXT NOT NULL,
    value INTEGER NOT NULL,
    receipt_id TEXT NOT NULL UNIQUE
        REFERENCES source_receipt (receipt_id),
    issuer TEXT NOT NULL,
    posted_at TEXT NOT NULL,
    superseded_at TEXT,
    UNIQUE (product, period, receipt_id)
);

CREATE TABLE IF NOT EXISTS posting_attempt (
    attempt_id TEXT PRIMARY KEY,
    receipt_id TEXT NOT NULL
        REFERENCES source_receipt (receipt_id),
    product TEXT NOT NULL,
    period TEXT NOT NULL,
    internal_result TEXT NOT NULL
        CHECK (internal_result IN ('applied', 'failed')),
    outer_result TEXT NOT NULL
        CHECK (outer_result IN ('committed', 'rolled_back', 'failed')),
    detail TEXT,
    attempted_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_receipt_product_period
    ON source_receipt (product, period);

CREATE INDEX IF NOT EXISTS idx_attempt_receipt
    ON posting_attempt (receipt_id);

CREATE VIEW IF NOT EXISTS receipt_status AS
SELECT
    r.receipt_id,
    r.request_id,
    r.product,
    r.period,
    r.kind,
    r.value,
    r.issuer,
    r.received_at,
    r.note,
    CASE
        WHEN o.confirmation_id IS NULL THEN 'not_posted'
        WHEN o.superseded_at IS NOT NULL THEN 'superseded'
        ELSE 'posted'
    END AS status,
    o.confirmation_id,
    o.period AS posted_period,
    o.superseded_at,
    o.posted_at
FROM source_receipt AS r
LEFT JOIN official_confirmation AS o
    ON o.receipt_id = r.receipt_id;

CREATE TRIGGER IF NOT EXISTS trg_official_single_current
BEFORE INSERT ON official_confirmation
BEGIN
    SELECT CASE
        WHEN EXISTS (
            SELECT 1 FROM official_confirmation
            WHERE product = NEW.product
              AND period = NEW.period
              AND superseded_at IS NULL
        )
        THEN RAISE(ABORT, 'product period already has a current confirmation')
    END;
END;

CREATE TRIGGER IF NOT EXISTS trg_official_receipt_matches
BEFORE INSERT ON official_confirmation
BEGIN
    SELECT CASE
        WHEN (
            SELECT product FROM source_receipt
            WHERE receipt_id = NEW.receipt_id
        ) <> NEW.product
        THEN RAISE(ABORT, 'official product does not match source receipt')
    END;
    SELECT CASE
        WHEN (
            SELECT period FROM source_receipt
            WHERE receipt_id = NEW.receipt_id
        ) <> NEW.period
        THEN RAISE(ABORT, 'official period does not match source receipt')
    END;
    SELECT CASE
        WHEN (
            SELECT value FROM source_receipt
            WHERE receipt_id = NEW.receipt_id
        ) <> NEW.value
        THEN RAISE(ABORT, 'official value does not match source receipt')
    END;
    SELECT CASE
        WHEN (
            SELECT issuer FROM source_receipt
            WHERE receipt_id = NEW.receipt_id
        ) <> NEW.issuer
        THEN RAISE(ABORT, 'official issuer does not match source receipt')
    END;
END;

PRAGMA user_version = 1;
