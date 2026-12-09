CREATE TABLE identities (
    identity_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('confirmed', 'pending'))
);

CREATE TABLE numbers (
    number TEXT PRIMARY KEY,
    identity_id TEXT NOT NULL REFERENCES identities(identity_id),
    kind TEXT NOT NULL CHECK (kind IN ('legacy', 'temporary', 'current')),
    valid_from TEXT NOT NULL,
    valid_to TEXT
);

CREATE TABLE identity_confirmations (
    confirmation_id TEXT PRIMARY KEY,
    identity_id TEXT NOT NULL REFERENCES identities(identity_id),
    state TEXT NOT NULL CHECK (state IN ('confirmed', 'pending', 'withdrawn')),
    signed_at TEXT,
    effective_from TEXT NOT NULL,
    effective_to TEXT,
    note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE migration_tickets (
    ticket_id TEXT PRIMARY KEY,
    from_number TEXT NOT NULL REFERENCES numbers(number),
    to_number TEXT NOT NULL REFERENCES numbers(number),
    signed_at TEXT NOT NULL,
    effective_at TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('valid', 'void')),
    note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE pending_candidates (
    candidate_id TEXT PRIMARY KEY,
    number TEXT NOT NULL REFERENCES numbers(number),
    note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE service_accounts (
    account_id TEXT PRIMARY KEY,
    number TEXT NOT NULL REFERENCES numbers(number),
    service_date TEXT NOT NULL,
    review_status TEXT NOT NULL CHECK (review_status IN ('approved', 'rejected')),
    reviewed_at TEXT NOT NULL
);

CREATE TABLE report_editions (
    edition_id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    issued_at TEXT NOT NULL,
    signed_at TEXT NOT NULL,
    previous_edition_id TEXT REFERENCES report_editions(edition_id),
    policy TEXT NOT NULL CHECK (policy IN ('legacy', 'current')),
    attribution TEXT NOT NULL,
    window_from TEXT NOT NULL,
    window_to TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE edition_identities (
    edition_id TEXT NOT NULL REFERENCES report_editions(edition_id),
    identity_id TEXT NOT NULL REFERENCES identities(identity_id),
    attribution_number TEXT NOT NULL REFERENCES numbers(number),
    state TEXT NOT NULL CHECK (state IN ('confirmed', 'pending')),
    PRIMARY KEY (edition_id, identity_id)
);

CREATE TABLE edition_scenarios (
    edition_id TEXT NOT NULL REFERENCES report_editions(edition_id),
    scenario_id TEXT NOT NULL,
    label TEXT NOT NULL,
    canonical INTEGER NOT NULL CHECK (canonical IN (0, 1)),
    reason TEXT NOT NULL,
    PRIMARY KEY (edition_id, scenario_id)
);

CREATE TABLE edition_tickets (
    edition_id TEXT NOT NULL REFERENCES report_editions(edition_id),
    scenario_id TEXT NOT NULL,
    ticket_id TEXT NOT NULL REFERENCES migration_tickets(ticket_id),
    applied INTEGER NOT NULL CHECK (applied IN (0, 1)),
    note TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (edition_id, scenario_id, ticket_id),
    FOREIGN KEY (edition_id, scenario_id)
        REFERENCES edition_scenarios(edition_id, scenario_id)
);

CREATE TABLE edition_aliases (
    edition_id TEXT NOT NULL REFERENCES report_editions(edition_id),
    scenario_id TEXT NOT NULL,
    from_identity_id TEXT NOT NULL REFERENCES identities(identity_id),
    to_identity_id TEXT NOT NULL REFERENCES identities(identity_id),
    note TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (edition_id, scenario_id, from_identity_id),
    FOREIGN KEY (edition_id, scenario_id)
        REFERENCES edition_scenarios(edition_id, scenario_id)
);

CREATE TABLE report_resolution (
    edition_id TEXT NOT NULL REFERENCES report_editions(edition_id),
    service_date TEXT NOT NULL,
    scenario_id TEXT NOT NULL,
    number TEXT NOT NULL,
    resolved_number TEXT,
    resolved_identity_id TEXT,
    group_id TEXT,
    ticket_id TEXT,
    state TEXT NOT NULL CHECK (
        state IN ('confirmed', 'pending', 'out_of_scope')
    ),
    review_status TEXT NOT NULL CHECK (review_status IN ('approved', 'rejected')),
    note TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (edition_id, service_date, scenario_id, number)
);

CREATE TABLE report_daily (
    edition_id TEXT NOT NULL REFERENCES report_editions(edition_id),
    service_date TEXT NOT NULL,
    scenario_id TEXT NOT NULL,
    group_id TEXT NOT NULL,
    attribution TEXT NOT NULL,
    current_number TEXT NOT NULL,
    denominator INTEGER NOT NULL,
    numerator INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('covered', 'uncovered')),
    lower_num INTEGER NOT NULL,
    upper_num INTEGER NOT NULL,
    lower_den INTEGER NOT NULL,
    upper_den INTEGER NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (edition_id, service_date, scenario_id, group_id)
);

CREATE TABLE report_pending (
    edition_id TEXT NOT NULL REFERENCES report_editions(edition_id),
    service_date TEXT NOT NULL,
    scenario_id TEXT NOT NULL,
    group_id TEXT NOT NULL,
    numbers TEXT NOT NULL,
    reason TEXT NOT NULL CHECK (
        reason IN ('unconfirmed_identity', 'conflicting_tickets')
    ),
    lower_num INTEGER NOT NULL,
    upper_num INTEGER NOT NULL,
    lower_den INTEGER NOT NULL,
    upper_den INTEGER NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (edition_id, service_date, scenario_id, group_id)
);

CREATE TABLE report_conflict (
    edition_id TEXT NOT NULL REFERENCES report_editions(edition_id),
    service_date TEXT NOT NULL,
    group_id TEXT NOT NULL,
    numbers TEXT NOT NULL,
    canonical_scenario_id TEXT NOT NULL,
    canonical_denominator INTEGER NOT NULL,
    canonical_numerator INTEGER NOT NULL,
    lower_num INTEGER NOT NULL,
    upper_num INTEGER NOT NULL,
    lower_den INTEGER NOT NULL,
    upper_den INTEGER NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (edition_id, service_date, group_id)
);

CREATE TABLE edition_changes (
    edition_id TEXT NOT NULL REFERENCES report_editions(edition_id),
    against_edition_id TEXT NOT NULL,
    service_date TEXT NOT NULL,
    group_id TEXT NOT NULL,
    before_denominator INTEGER,
    before_numerator INTEGER,
    before_attribution TEXT,
    after_denominator INTEGER NOT NULL,
    after_numerator INTEGER NOT NULL,
    after_attribution TEXT NOT NULL,
    change_kind TEXT NOT NULL CHECK (
        change_kind IN ('added', 'removed', 'changed')
    ),
    reason TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (edition_id, against_edition_id, service_date, group_id)
);

CREATE VIEW report_channels AS
SELECT
    d.edition_id,
    e.label AS edition_label,
    e.signed_at AS edition_signed_at,
    e.policy AS edition_policy,
    d.service_date,
    d.scenario_id,
    s.label AS scenario_label,
    s.canonical,
    d.group_id,
    i.display_name,
    d.attribution,
    d.current_number,
    d.denominator,
    d.numerator,
    d.status,
    d.lower_num,
    d.upper_num,
    d.lower_den,
    d.upper_den,
    d.note
FROM report_daily d
JOIN report_editions e ON e.edition_id = d.edition_id
JOIN edition_scenarios s
    ON s.edition_id = d.edition_id AND s.scenario_id = d.scenario_id
JOIN identities i ON i.identity_id = d.group_id;

CREATE VIEW report_totals AS
SELECT
    edition_id,
    scenario_id,
    service_date,
    sum(denominator) AS denominator,
    sum(numerator) AS numerator,
    CASE
        WHEN sum(denominator) = 0 THEN NULL
        ELSE round(
            cast(sum(numerator) AS REAL) / sum(denominator) * 100, 1
        )
    END AS coverage_percent
FROM report_daily
GROUP BY edition_id, scenario_id, service_date;

CREATE VIEW report_scenario_totals AS
SELECT
    edition_id,
    scenario_id,
    service_date,
    sum(denominator) AS denominator,
    sum(numerator) AS numerator
FROM report_daily
GROUP BY edition_id, scenario_id, service_date;

CREATE VIEW report_pending_totals AS
SELECT
    edition_id,
    service_date,
    scenario_id,
    sum(lower_num) AS lower_num,
    sum(upper_num) AS upper_num,
    sum(lower_den) AS lower_den,
    sum(upper_den) AS upper_den
FROM report_pending
WHERE reason = 'unconfirmed_identity'
GROUP BY edition_id, service_date, scenario_id;

CREATE VIEW report_scenario_bounds AS
SELECT
    t.edition_id,
    t.service_date,
    t.scenario_id,
    t.numerator + coalesce(p.lower_num, 0) AS lower_num,
    t.numerator + coalesce(p.upper_num, 0) AS upper_num,
    t.denominator + coalesce(p.lower_den, 0) AS lower_den,
    t.denominator + coalesce(p.upper_den, 0) AS upper_den
FROM report_scenario_totals t
LEFT JOIN report_pending_totals p
    ON p.edition_id = t.edition_id
    AND p.service_date = t.service_date
    AND p.scenario_id = t.scenario_id;

CREATE VIEW report_bounds AS
SELECT
    t.edition_id,
    t.service_date,
    t.scenario_id,
    t.denominator AS confirmed_denominator,
    t.numerator AS confirmed_numerator,
    t.numerator + coalesce(p.lower_num, 0) AS lower_num,
    t.numerator + coalesce(p.upper_num, 0) AS upper_num,
    t.denominator + coalesce(p.lower_den, 0) AS lower_den,
    t.denominator + coalesce(p.upper_den, 0) AS upper_den
FROM report_scenario_totals t
LEFT JOIN report_pending_totals p
    ON p.edition_id = t.edition_id
    AND p.service_date = t.service_date
    AND p.scenario_id = t.scenario_id;

CREATE VIEW report_scenario_changes AS
SELECT
    c.edition_id,
    c.service_date,
    c.scenario_id,
    s.label AS scenario_label,
    c.group_id,
    i.display_name,
    b.attribution AS canonical_attribution,
    c.attribution AS scenario_attribution,
    b.denominator AS canonical_denominator,
    b.numerator AS canonical_numerator,
    c.denominator AS scenario_denominator,
    c.numerator AS scenario_numerator,
    c.denominator - b.denominator AS denominator_delta,
    c.numerator - b.numerator AS numerator_delta
FROM report_daily c
JOIN report_daily b
    ON b.edition_id = c.edition_id
    AND b.service_date = c.service_date
    AND b.group_id = c.group_id
    AND b.scenario_id = (
        SELECT canonical_id.scenario_id
        FROM edition_scenarios canonical_id
        WHERE canonical_id.edition_id = c.edition_id
        AND canonical_id.canonical = 1
    )
JOIN edition_scenarios s
    ON s.edition_id = c.edition_id AND s.scenario_id = c.scenario_id
JOIN identities i ON i.identity_id = c.group_id
WHERE c.scenario_id != b.scenario_id
AND (
    c.denominator != b.denominator
    OR c.numerator != b.numerator
    OR c.attribution != b.attribution
);

CREATE VIEW report_scenario_total_changes AS
SELECT
    c.edition_id,
    c.service_date,
    c.scenario_id,
    s.label AS scenario_label,
    b.denominator AS canonical_denominator,
    b.numerator AS canonical_numerator,
    c.denominator AS scenario_denominator,
    c.numerator AS scenario_numerator,
    c.denominator - b.denominator AS denominator_delta,
    c.numerator - b.numerator AS numerator_delta
FROM report_scenario_totals c
JOIN report_scenario_totals b
    ON b.edition_id = c.edition_id
    AND b.service_date = c.service_date
    AND b.scenario_id = (
        SELECT canonical_id.scenario_id
        FROM edition_scenarios canonical_id
        WHERE canonical_id.edition_id = c.edition_id
        AND canonical_id.canonical = 1
    )
JOIN edition_scenarios s
    ON s.edition_id = c.edition_id AND s.scenario_id = c.scenario_id
WHERE c.scenario_id != b.scenario_id
AND (c.denominator != b.denominator OR c.numerator != b.numerator);

CREATE VIEW report_edition_scenario_changes AS
SELECT
    c.edition_id,
    c.service_date,
    c.scenario_id,
    s.label AS scenario_label,
    c.denominator AS scenario_denominator,
    c.numerator AS scenario_numerator,
    b.denominator AS canonical_denominator,
    b.numerator AS canonical_numerator,
    c.denominator - b.denominator AS denominator_delta,
    c.numerator - b.numerator AS numerator_delta
FROM report_scenario_totals c
JOIN report_scenario_totals b
    ON b.edition_id = c.edition_id
    AND b.service_date = c.service_date
    AND b.scenario_id = (
        SELECT canonical_id.scenario_id
        FROM edition_scenarios canonical_id
        WHERE canonical_id.edition_id = c.edition_id
        AND canonical_id.canonical = 1
    )
JOIN edition_scenarios s
    ON s.edition_id = c.edition_id AND s.scenario_id = c.scenario_id
WHERE c.scenario_id != b.scenario_id
AND (c.denominator != b.denominator OR c.numerator != b.numerator);

CREATE VIEW report_ticket_timeline AS
SELECT
    t.edition_id,
    e.label AS edition_label,
    e.signed_at AS edition_signed_at,
    t.scenario_id,
    s.label AS scenario_label,
    s.canonical,
    t.ticket_id,
    m.from_number,
    m.to_number,
    m.state,
    m.signed_at,
    substr(m.signed_at, 1, 10) AS signed_date,
    m.effective_at,
    substr(m.effective_at, 1, 10) AS effective_date,
    t.applied,
    CASE
        WHEN substr(m.signed_at, 1, 10) <= substr(e.signed_at, 1, 10)
        THEN 'signed_by_issue'
        ELSE 'not_signed_by_issue'
    END AS signature_basis,
    t.note
FROM edition_tickets t
JOIN migration_tickets m ON m.ticket_id = t.ticket_id
JOIN report_editions e ON e.edition_id = t.edition_id
JOIN edition_scenarios s
    ON s.edition_id = t.edition_id AND s.scenario_id = t.scenario_id;

CREATE VIEW report_confirmation_timeline AS
SELECT
    e.edition_id,
    r.label AS edition_label,
    r.signed_at AS edition_signed_at,
    e.identity_id,
    i.display_name,
    e.attribution_number,
    e.state AS edition_state,
    c.confirmation_id,
    c.state AS confirmation_state,
    c.signed_at,
    substr(c.signed_at, 1, 10) AS signed_date,
    c.effective_from,
    c.effective_to,
    CASE
        WHEN c.state = 'confirmed'
             AND c.signed_at IS NOT NULL
             AND substr(c.signed_at, 1, 10) <= substr(r.signed_at, 1, 10)
        THEN 'signed_by_issue'
        ELSE 'not_signed_by_issue'
    END AS signature_basis,
    CASE
        WHEN c.state = 'confirmed'
             AND c.signed_at IS NOT NULL
             AND substr(c.signed_at, 1, 10) <= substr(r.signed_at, 1, 10)
             AND c.effective_from <= r.window_to
             AND (c.effective_to IS NULL OR c.effective_to >= r.window_from)
        THEN 'in_window'
        ELSE 'out_of_window'
    END AS window_basis,
    c.note
FROM edition_identities e
JOIN report_editions r ON r.edition_id = e.edition_id
JOIN identities i ON i.identity_id = e.identity_id
JOIN identity_confirmations c ON c.identity_id = e.identity_id;

CREATE VIEW report_identity_numbers AS
SELECT
    i.identity_id,
    i.display_name,
    n.number,
    n.kind,
    n.valid_from,
    n.valid_to,
    EXISTS (
        SELECT 1 FROM migration_tickets t
        WHERE t.to_number = n.number AND t.state = 'valid'
    ) AS reached_by_ticket
FROM identities i
JOIN numbers n ON n.identity_id = i.identity_id;

CREATE VIEW report_number_history AS
SELECT
    t.ticket_id,
    t.from_number,
    t.to_number,
    t.signed_at,
    substr(t.signed_at, 1, 10) AS signed_date,
    t.effective_at,
    substr(t.effective_at, 1, 10) AS effective_date,
    t.state,
    t.note,
    n.identity_id AS to_identity_id,
    i.display_name AS to_display_name
FROM migration_tickets t
JOIN numbers n ON n.number = t.to_number
JOIN identities i ON i.identity_id = n.identity_id;

CREATE VIEW report_impact AS
SELECT
    c.edition_id,
    e.label AS edition_label,
    c.against_edition_id,
    p.label AS against_edition_label,
    c.service_date,
    c.group_id,
    i.display_name,
    c.change_kind,
    c.before_denominator,
    c.before_numerator,
    c.before_attribution,
    c.after_denominator,
    c.after_numerator,
    c.after_attribution,
    c.reason
FROM edition_changes c
JOIN report_editions e ON e.edition_id = c.edition_id
JOIN report_editions p ON p.edition_id = c.against_edition_id
JOIN identities i ON i.identity_id = c.group_id;

CREATE VIEW report_review_queue AS
SELECT
    p.edition_id,
    e.label AS edition_label,
    p.service_date,
    p.scenario_id,
    p.group_id,
    i.display_name,
    p.numbers,
    p.reason,
    p.lower_num,
    p.upper_num,
    p.lower_den,
    p.upper_den,
    p.note
FROM report_pending p
JOIN report_editions e ON e.edition_id = p.edition_id
JOIN identities i ON i.identity_id = p.group_id
UNION ALL
SELECT
    c.edition_id,
    e.label AS edition_label,
    c.service_date,
    (
        SELECT canonical_id.scenario_id
        FROM edition_scenarios canonical_id
        WHERE canonical_id.edition_id = c.edition_id
        AND canonical_id.canonical = 1
    ) AS scenario_id,
    c.group_id,
    i.display_name,
    c.numbers,
    'conflicting_tickets' AS reason,
    c.lower_num,
    c.upper_num,
    c.lower_den,
    c.upper_den,
    c.note
FROM report_conflict c
JOIN report_editions e ON e.edition_id = c.edition_id
JOIN identities i ON i.identity_id = c.group_id;

CREATE VIEW report_edition_scope AS
SELECT
    c.edition_id,
    e.label AS edition_label,
    c.scenario_id,
    s.label AS scenario_label,
    c.service_date,
    c.group_id,
    i.display_name,
    b.attribution AS previous_attribution,
    b.denominator AS previous_denominator,
    b.numerator AS previous_numerator,
    c.attribution AS scenario_attribution,
    c.denominator AS scenario_denominator,
    c.numerator AS scenario_numerator,
    c.denominator - b.denominator AS denominator_delta,
    c.numerator - b.numerator AS numerator_delta
FROM report_daily c
JOIN report_editions e ON e.edition_id = c.edition_id
JOIN report_editions pe ON pe.edition_id = e.previous_edition_id
JOIN edition_scenarios s
    ON s.edition_id = c.edition_id AND s.scenario_id = c.scenario_id
JOIN identities i ON i.identity_id = c.group_id
JOIN report_daily b
    ON b.edition_id = e.previous_edition_id
    AND b.service_date = c.service_date
    AND b.group_id = c.group_id
    AND b.scenario_id = (
        SELECT canonical_id.scenario_id
        FROM edition_scenarios canonical_id
        WHERE canonical_id.edition_id = e.previous_edition_id
        AND canonical_id.canonical = 1
    )
WHERE e.previous_edition_id IS NOT NULL
AND c.service_date >= pe.window_from
AND c.service_date <= pe.window_to
AND (
    c.denominator != b.denominator
    OR c.numerator != b.numerator
    OR c.attribution != b.attribution
)
UNION ALL
SELECT
    c.edition_id,
    e.label AS edition_label,
    c.scenario_id,
    s.label AS scenario_label,
    c.service_date,
    c.group_id,
    i.display_name,
    NULL AS previous_attribution,
    NULL AS previous_denominator,
    NULL AS previous_numerator,
    c.attribution AS scenario_attribution,
    c.denominator AS scenario_denominator,
    c.numerator AS scenario_numerator,
    c.denominator AS denominator_delta,
    c.numerator AS numerator_delta
FROM report_daily c
JOIN report_editions e ON e.edition_id = c.edition_id
JOIN report_editions pe ON pe.edition_id = e.previous_edition_id
JOIN edition_scenarios s
    ON s.edition_id = c.edition_id AND s.scenario_id = c.scenario_id
JOIN identities i ON i.identity_id = c.group_id
WHERE e.previous_edition_id IS NOT NULL
AND c.service_date >= pe.window_from
AND c.service_date <= pe.window_to
AND NOT EXISTS (
    SELECT 1 FROM report_daily b
    WHERE b.edition_id = e.previous_edition_id
    AND b.service_date = c.service_date
    AND b.group_id = c.group_id
    AND b.scenario_id = (
        SELECT canonical_id.scenario_id
        FROM edition_scenarios canonical_id
        WHERE canonical_id.edition_id = e.previous_edition_id
        AND canonical_id.canonical = 1
    )
);

CREATE VIEW report_edition_totals AS
SELECT
    e.edition_id,
    e.label,
    e.issued_at,
    e.signed_at,
    e.previous_edition_id,
    s.scenario_id,
    s.label AS scenario_label,
    s.canonical,
    count(DISTINCT d.service_date) AS service_days,
    sum(d.denominator) AS denominator_total,
    sum(d.numerator) AS numerator_total
FROM report_editions e
JOIN edition_scenarios s ON s.edition_id = e.edition_id
JOIN report_daily d
    ON d.edition_id = e.edition_id AND d.scenario_id = s.scenario_id
GROUP BY
    e.edition_id, e.label, e.issued_at, e.signed_at,
    e.previous_edition_id, s.scenario_id, s.label, s.canonical;

CREATE VIEW report_edition_impact AS
SELECT
    c.edition_id,
    e.label AS edition_label,
    c.against_edition_id,
    p.label AS against_edition_label,
    count(*) AS changed_rows,
    sum(abs(coalesce(c.after_numerator, 0) - coalesce(c.before_numerator, 0))) AS numerator_movement,
    sum(abs(coalesce(c.after_denominator, 0) - coalesce(c.before_denominator, 0))) AS denominator_movement,
    min(c.service_date) AS first_changed_date,
    max(c.service_date) AS last_changed_date
FROM edition_changes c
JOIN report_editions e ON e.edition_id = c.edition_id
JOIN report_editions p ON p.edition_id = c.against_edition_id
GROUP BY c.edition_id, e.label, c.against_edition_id, p.label;
