"""工单时效诊断核心引擎。

双截止模型
----------
每个发布版本（releases）有两个时点：

* ``business_cutoff_at`` 业务截止：要回答的业务时点（例如周三 12:00）。
  只有 ``biz_at <= business_cutoff_at`` 的业务事实参与当时状态与段时长。
* ``evidence_cutoff_at`` 证据截止：证据池收录截止（通常等于发布签发
  ``signed_at`` 或补齐发布时间）。只有 ``evidence_at <= evidence_cutoff_at``
  的票被该版本采用。

快照表（snap_*）在构建时物化并带内容摘要；局部复查只允许追加新发布版本，
绝不回写既有 release 的快照，从而保证其它时间段旧版不变。
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

PKG_DIR = Path(__file__).resolve().parents[1]
SOURCE_DIR = PKG_DIR / "data" / "source"
REVIEW_DIR = PKG_DIR / "data" / "review"
DATA_DIR = PKG_DIR / "data"
DEFAULT_DB = DATA_DIR / "workorder_diagnostic.db"
SHARD_DIR = DATA_DIR / "shards"
BUILDER_ID = "workorder-diagnostic/1.0"

TIMESTAMP_FMT = "%Y-%m-%d %H:%M:%S"

STATE_LABELS = {
    "TRUE_CLOSED": "真正已结（闭环票齐备）",
    "CLOSED_PENDING_AUDIT": "已办结待审核证明",
    "IN_TRANSIT": "在途办理中",
    "RECEIVED": "已接收待办理",
    "NOT_OPENED": "业务截止后才接收（本版不覆盖）",
}

KIND_LABELS = {
    "PROMISE": "承诺时限票",
    "RECEIPT": "接收票（接收表）",
    "SEGMENT_HANDLE": "办理段记录票",
    "ORDER_ISSUE": "工单签发/办结票",
    "REOPEN_REISSUE": "重开票",
    "AUDIT_PROOF": "审核证明",
    "STATUS_ROW": "状态表行票",
    "NOTE": "过程记录票",
    "REVIEW_PROOF": "局部复查补证票",
    "REVIEW_NOTE": "局部复查核对票",
}


def parse_ts(value: str | None) -> datetime | None:
    if value is None or value == "":
        return None
    return datetime.strptime(value.strip(), TIMESTAMP_FMT)


def minutes_between(later: str | None, earlier: str | None) -> int | None:
    a = parse_ts(later)
    b = parse_ts(earlier)
    if a is None or b is None:
        return None
    return int((a - b).total_seconds() // 60)


def sha256_canonical(obj: Any) -> str:
    payload = json.dumps(
        obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def read_csv_rows(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        return [dict(row) for row in csv.DictReader(handle)]


def _norm(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

SCHEMA_SQL = """
CREATE TABLE departments (
    department_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    role_note TEXT
);
CREATE TABLE work_orders (
    order_id TEXT PRIMARY KEY,
    department_id TEXT NOT NULL REFERENCES departments(department_id),
    order_type TEXT NOT NULL,
    title TEXT NOT NULL,
    received_at TEXT NOT NULL,
    closure_audit_required INTEGER NOT NULL DEFAULT 0,
    current_status TEXT NOT NULL,
    current_status_at TEXT NOT NULL
);
CREATE TABLE commitments (
    commitment_id TEXT PRIMARY KEY,
    department_id TEXT NOT NULL,
    order_type TEXT NOT NULL,
    promise_minutes INTEGER NOT NULL,
    effective_from TEXT NOT NULL,
    effective_to TEXT,
    source_ticket_id TEXT,
    note TEXT
);
CREATE TABLE segments (
    segment_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    department_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    segment_kind TEXT NOT NULL,
    started_at TEXT NOT NULL,
    commitment_id TEXT NOT NULL,
    note TEXT
);
CREATE TABLE releases (
    release_id TEXT PRIMARY KEY,
    release_code TEXT NOT NULL,
    label TEXT NOT NULL,
    period TEXT NOT NULL,
    business_cutoff_at TEXT NOT NULL,
    evidence_cutoff_at TEXT NOT NULL,
    signed_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    supplement_of TEXT,
    note TEXT
);
CREATE TABLE raw_receiving (
    receive_id TEXT PRIMARY KEY,
    week_label TEXT NOT NULL,
    received_at TEXT NOT NULL,
    department_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    channel TEXT,
    title TEXT,
    promise_minutes INTEGER
);
CREATE TABLE raw_status (
    status_row_id TEXT PRIMARY KEY,
    export_batch TEXT NOT NULL,
    exported_at TEXT NOT NULL,
    department_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    current_status TEXT NOT NULL,
    status_label TEXT,
    last_event_at TEXT,
    closed_duration_min INTEGER,
    note TEXT
);
CREATE TABLE tickets (
    ticket_id TEXT PRIMARY KEY,
    department_id TEXT NOT NULL,
    order_id TEXT,
    ticket_kind TEXT NOT NULL,
    source_table TEXT NOT NULL,
    source_row_id TEXT,
    biz_at TEXT NOT NULL,
    evidence_at TEXT NOT NULL,
    seg_start_at TEXT,
    seg_end_at TEXT,
    segment_id TEXT,
    commitment_id TEXT,
    status_value TEXT,
    required_for_closure INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL,
    batch_id TEXT
);
CREATE TABLE review_batches (
    batch_id TEXT PRIMARY KEY,
    department_id TEXT,
    source_file TEXT,
    applied_at_label TEXT,
    release_id TEXT,
    note TEXT
);
CREATE TABLE snap_order_state (
    release_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    department_id TEXT NOT NULL,
    state_class TEXT NOT NULL,
    latest_status TEXT,
    closed_segment_minutes INTEGER NOT NULL,
    open_segment_minutes INTEGER NOT NULL,
    true_closed_minutes INTEGER NOT NULL,
    sla_result TEXT NOT NULL,
    promise_minutes INTEGER,
    missing_closure_evidence TEXT,
    used_ticket_ids TEXT NOT NULL,
    used_commitment_ids TEXT NOT NULL,
    row_digest TEXT NOT NULL,
    PRIMARY KEY (release_id, order_id)
) WITHOUT ROWID;
CREATE TABLE snap_segment_state (
    release_id TEXT NOT NULL,
    segment_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    department_id TEXT NOT NULL,
    included INTEGER NOT NULL,
    closed INTEGER NOT NULL,
    asof_minutes INTEGER NOT NULL,
    included_minutes INTEGER NOT NULL,
    promise_minutes INTEGER,
    sla_result TEXT NOT NULL,
    supporting_ticket_ids TEXT NOT NULL,
    linked_ticket_ids TEXT NOT NULL,
    excluded_reason TEXT,
    row_digest TEXT NOT NULL,
    PRIMARY KEY (release_id, segment_id)
) WITHOUT ROWID;
CREATE TABLE snap_ticket_usage (
    release_id TEXT NOT NULL,
    ticket_id TEXT NOT NULL,
    admitted INTEGER NOT NULL,
    decision TEXT NOT NULL,
    used_for TEXT NOT NULL,
    PRIMARY KEY (release_id, ticket_id, used_for)
) WITHOUT ROWID;
CREATE TABLE snap_release_metrics (
    release_id TEXT PRIMARY KEY,
    release_code TEXT NOT NULL,
    business_cutoff_at TEXT NOT NULL,
    evidence_cutoff_at TEXT NOT NULL,
    signed_at TEXT NOT NULL,
    true_closed_order_count INTEGER NOT NULL,
    true_closed_minutes INTEGER NOT NULL,
    pending_audit_count INTEGER NOT NULL,
    in_transit_order_count INTEGER NOT NULL,
    not_opened_count INTEGER NOT NULL,
    in_transit_minutes INTEGER NOT NULL,
    excluded_segment_minutes INTEGER NOT NULL,
    late_ticket_count INTEGER NOT NULL,
    snapshot_digest TEXT NOT NULL
);
CREATE TABLE release_manifest (
    release_id TEXT PRIMARY KEY,
    snapshot_digest TEXT NOT NULL,
    source_digest TEXT NOT NULL,
    order_rows INTEGER NOT NULL,
    segment_rows INTEGER NOT NULL,
    usage_rows INTEGER NOT NULL,
    builder_id TEXT NOT NULL
);
CREATE TABLE build_meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE INDEX idx_tickets_order ON tickets(order_id);
CREATE INDEX idx_tickets_department ON tickets(department_id);
CREATE INDEX idx_tickets_segment ON tickets(segment_id);
CREATE INDEX idx_tickets_evidence ON tickets(evidence_at);
CREATE INDEX idx_tickets_batch ON tickets(batch_id);
CREATE INDEX idx_segments_order ON segments(order_id);
CREATE INDEX idx_raw_receiving_order ON raw_receiving(order_id);
CREATE INDEX idx_raw_status_status ON raw_status(current_status);
CREATE INDEX idx_snap_order_dept ON snap_order_state(department_id);
"""

VIEWS_SQL = """
CREATE VIEW v_release_board AS
SELECT
    r.release_id, r.release_code, r.label AS release_label, r.kind AS release_kind,
    r.period, r.business_cutoff_at, r.evidence_cutoff_at, r.signed_at,
    o.order_id, o.department_id, d.name AS department_name,
    o.order_type, o.title, o.closure_audit_required,
    s.state_class,
    CASE s.state_class WHEN 'TRUE_CLOSED' THEN '真正已结'
                       WHEN 'CLOSED_PENDING_AUDIT' THEN '已办结待审核'
                       WHEN 'IN_TRANSIT' THEN '在途'
                       WHEN 'RECEIVED' THEN '已接收'
                       WHEN 'NOT_OPENED' THEN '截止后接收'
                       ELSE s.state_class END AS state_label,
    s.latest_status,
    s.closed_segment_minutes, s.open_segment_minutes, s.true_closed_minutes,
    s.sla_result, s.promise_minutes, s.missing_closure_evidence,
    s.used_ticket_ids, s.used_commitment_ids
FROM releases r
JOIN snap_order_state s ON s.release_id = r.release_id
JOIN work_orders o ON o.order_id = s.order_id
JOIN departments d ON d.department_id = o.department_id;

CREATE VIEW v_release_segments AS
SELECT
    r.release_id, r.release_code, r.label AS release_label, r.business_cutoff_at,
    q.segment_id, g.order_id, g.department_id, g.seq, g.segment_kind,
    g.started_at, g.commitment_id, c.promise_minutes,
    q.included, q.closed, q.asof_minutes, q.included_minutes, q.sla_result,
    q.supporting_ticket_ids, q.linked_ticket_ids, q.excluded_reason
FROM releases r
JOIN snap_segment_state q ON q.release_id = r.release_id
JOIN segments g ON g.segment_id = q.segment_id
LEFT JOIN commitments c ON c.commitment_id = g.commitment_id;

CREATE VIEW v_ticket_provenance AS
SELECT
    u.release_id, r.release_code, r.label AS release_label,
    u.ticket_id, t.department_id, t.order_id, t.ticket_kind,
    CASE t.ticket_kind WHEN 'PROMISE' THEN '承诺时限票'
                       WHEN 'RECEIPT' THEN '接收票'
                       WHEN 'SEGMENT_HANDLE' THEN '办理段记录票'
                       WHEN 'ORDER_ISSUE' THEN '签发/办结票'
                       WHEN 'REOPEN_REISSUE' THEN '重开票'
                       WHEN 'AUDIT_PROOF' THEN '审核证明'
                       WHEN 'STATUS_ROW' THEN '状态表行票'
                       WHEN 'NOTE' THEN '过程记录票'
                       WHEN 'REVIEW_PROOF' THEN '复查补证票'
                       WHEN 'REVIEW_NOTE' THEN '复查核对票'
                       ELSE t.ticket_kind END AS ticket_kind_label,
    t.source_table, t.source_row_id, t.biz_at, t.evidence_at,
    t.segment_id, t.commitment_id, t.status_value, t.title,
    u.admitted, u.decision, u.used_for
FROM snap_ticket_usage u
JOIN tickets t ON t.ticket_id = u.ticket_id
JOIN releases r ON r.release_id = u.release_id;

CREATE VIEW v_late_tickets AS
SELECT
    r.release_id, r.release_code, r.label AS release_label,
    r.signed_at, r.evidence_cutoff_at, r.business_cutoff_at,
    t.ticket_id, t.department_id, t.order_id, t.ticket_kind,
    t.title, t.biz_at, t.evidence_at,
    ROUND((julianday(t.evidence_at) - julianday(r.signed_at)) * 1440)
        AS delay_minutes_vs_signoff,
    CASE WHEN t.evidence_at <= r.evidence_cutoff_at THEN 1 ELSE 0 END AS admitted_in_release,
    (SELECT GROUP_CONCAT(r2.release_code, '|')
       FROM releases r2
      WHERE r2.business_cutoff_at = r.business_cutoff_at
        AND r2.evidence_cutoff_at >= t.evidence_at) AS same_business_codes_admitting
FROM releases r
CROSS JOIN tickets t
WHERE t.evidence_at > r.evidence_cutoff_at;

CREATE VIEW v_excluded_intransit AS
SELECT
    q.release_id, r.release_code, r.label AS release_label, r.business_cutoff_at,
    q.segment_id, g.order_id, g.department_id, g.segment_kind, g.started_at,
    q.asof_minutes AS excluded_in_transit_minutes,
    q.supporting_ticket_ids, q.linked_ticket_ids,
    (SELECT MIN(t.evidence_at) FROM tickets t WHERE t.segment_id = q.segment_id)
        AS earliest_evidence_at,
    (SELECT GROUP_CONCAT(q2.release_id, '|')
       FROM snap_segment_state q2
      WHERE q2.segment_id = q.segment_id AND q2.included = 1) AS releases_including_segment
FROM snap_segment_state q
JOIN releases r ON r.release_id = q.release_id
JOIN segments g ON g.segment_id = q.segment_id
WHERE q.included = 0
  AND q.excluded_reason = 'NO_ADMITTED_EVIDENCE'
  AND q.asof_minutes > 0;

CREATE VIEW v_true_closed_duration AS
SELECT
    b.release_id, b.release_code, b.release_label,
    b.department_id, b.order_id, b.state_class,
    b.true_closed_minutes, b.closed_segment_minutes, b.promise_minutes,
    b.sla_result, b.used_ticket_ids, b.missing_closure_evidence
FROM v_release_board b
WHERE b.state_class = 'TRUE_CLOSED';

CREATE VIEW v_key_cases AS
SELECT
    o.order_id, o.department_id, d.name AS department_name, o.title,
    r.release_id, r.release_code, r.label AS release_label, r.kind AS release_kind,
    r.business_cutoff_at, r.evidence_cutoff_at, r.signed_at,
    s.state_class,
    CASE s.state_class WHEN 'TRUE_CLOSED' THEN '真正已结'
                       WHEN 'CLOSED_PENDING_AUDIT' THEN '已办结待审核'
                       WHEN 'IN_TRANSIT' THEN '在途'
                       WHEN 'RECEIVED' THEN '已接收'
                       WHEN 'NOT_OPENED' THEN '截止后接收'
                       ELSE s.state_class END AS state_label,
    s.latest_status, s.closed_segment_minutes, s.open_segment_minutes,
    s.true_closed_minutes, s.sla_result, s.promise_minutes,
    s.missing_closure_evidence, s.used_ticket_ids
FROM work_orders o
JOIN departments d ON d.department_id = o.department_id
CROSS JOIN releases r
LEFT JOIN snap_order_state s
       ON s.release_id = r.release_id AND s.order_id = o.order_id
WHERE o.order_id IN ('WO-20261201-007', 'WO-20261201-014')
ORDER BY o.order_id, r.business_cutoff_at, r.evidence_cutoff_at;

CREATE VIEW v_legacy_current_panel AS
SELECT
    status_row_id, export_batch, exported_at, department_id, order_id,
    current_status, status_label, last_event_at,
    closed_duration_min AS legacy_closed_minutes, note
FROM raw_status
WHERE current_status = 'CLOSED';

CREATE VIEW v_panel_reconciliation AS
SELECT
    o.order_id, o.department_id, o.title,
    st.current_status AS legacy_current_status,
    st.closed_duration_min AS legacy_closed_minutes,
    max(CASE WHEN s.release_id = 'REL-20261202-NOON'
             THEN s.state_class END) AS r1_state,
    max(CASE WHEN s.release_id = 'REL-20261202-NOON'
             THEN s.closed_segment_minutes END) AS r1_closed_min,
    max(CASE WHEN s.release_id = 'REL-20261202-NOON'
             THEN s.open_segment_minutes END) AS r1_open_min,
    max(CASE WHEN s.release_id = 'REL-20261202-SUPP'
             THEN s.state_class END) AS r2_state,
    max(CASE WHEN s.release_id = 'REL-20261202-SUPP'
             THEN s.closed_segment_minutes END) AS r2_closed_min,
    max(CASE WHEN s.release_id = 'REL-20261202-SUPP'
             THEN s.open_segment_minutes END) AS r2_open_min,
    max(CASE WHEN s.release_id = 'REL-20261125-EVENING'
             THEN s.state_class END) AS r3_state,
    max(CASE WHEN s.release_id = 'REL-20261125-EVENING'
             THEN s.closed_segment_minutes END) AS r3_closed_min,
    max(CASE WHEN s.release_id = 'REL-20261125-EVENING'
             THEN s.open_segment_minutes END) AS r3_open_min
FROM work_orders o
LEFT JOIN raw_status st ON st.order_id = o.order_id
LEFT JOIN snap_order_state s ON s.order_id = o.order_id
GROUP BY o.order_id;

CREATE VIEW v_release_summary AS
SELECT m.*,
       (SELECT COUNT(*) FROM v_late_tickets l WHERE l.release_id = m.release_id)
           AS late_ticket_rows,
       (SELECT COALESCE(SUM(excluded_in_transit_minutes), 0)
          FROM v_excluded_intransit e WHERE e.release_id = m.release_id)
           AS excluded_intransit_minutes_view
FROM snap_release_metrics m;

CREATE VIEW v_panel_bridge AS
SELECT
    (SELECT COALESCE(SUM(legacy_closed_minutes), 0) FROM v_legacy_current_panel)
        AS legacy_now_closed_minutes,
    (SELECT COUNT(*) FROM v_legacy_current_panel)
        AS legacy_now_closed_orders,
    (SELECT COUNT(*) FROM raw_status WHERE current_status = 'REOPENED')
        AS current_reopened_orders,
    (SELECT true_closed_minutes FROM snap_release_metrics
      WHERE release_id = 'REL-20261202-NOON') AS r1_true_closed_minutes,
    (SELECT true_closed_minutes FROM snap_release_metrics
      WHERE release_id = 'REL-20261202-SUPP') AS r2_true_closed_minutes,
    (SELECT in_transit_minutes FROM snap_release_metrics
      WHERE release_id = 'REL-20261202-NOON') AS r1_intransit_minutes,
    (SELECT in_transit_minutes FROM snap_release_metrics
      WHERE release_id = 'REL-20261202-SUPP') AS r2_intransit_minutes,
    (SELECT excluded_segment_minutes FROM snap_release_metrics
      WHERE release_id = 'REL-20261202-NOON') AS r1_excluded_intransit_minutes,
    (SELECT excluded_segment_minutes FROM snap_release_metrics
      WHERE release_id = 'REL-20261202-SUPP') AS r2_excluded_intransit_minutes;
"""

CSV_TABLES = {
    "departments": "departments.csv",
    "work_orders": "work_orders.csv",
    "commitments": "commitments.csv",
    "segments": "segments.csv",
    "releases": "releases.csv",
    "raw_receiving": "raw_receiving.csv",
    "raw_status": "raw_status.csv",
    "tickets": "tickets.csv",
}

INT_COLUMNS = {
    "work_orders": {"closure_audit_required"},
    "commitments": {"promise_minutes"},
    "segments": {"seq"},
    "raw_receiving": {"promise_minutes"},
    "raw_status": {"closed_duration_min"},
    "tickets": {"required_for_closure"},
}


def connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def load_source_csvs(
    conn: sqlite3.Connection,
    source_dir: Path = SOURCE_DIR,
    department_filter: str | None = None,
) -> str:
    """把权威 CSV 装入原始表，返回源数据规范摘要。"""
    source_blob: list[Any] = []
    for table, filename in CSV_TABLES.items():
        rows = read_csv_rows(source_dir / filename)
        if department_filter is not None:
            if table == "departments":
                rows = [r for r in rows if r["department_id"] == department_filter]
            elif table in {
                "work_orders",
                "commitments",
                "segments",
                "raw_receiving",
                "raw_status",
                "tickets",
            }:
                rows = [r for r in rows if r.get("department_id") == department_filter]
            # releases 为跨部门发布定义，分片库中保留全部版本定义
        source_blob.append({table: rows})
        if not rows:
            continue
        columns = list(rows[0].keys())
        placeholders = ",".join("?" for _ in columns)
        col_sql = ",".join(columns)
        int_cols = INT_COLUMNS.get(table, set())
        for row in rows:
            values = []
            for col in columns:
                raw = _norm(row.get(col))
                if raw is None:
                    values.append(None)
                elif col in int_cols:
                    values.append(int(raw))
                else:
                    values.append(raw)
            conn.execute(
                f"INSERT INTO {table} ({col_sql}) VALUES ({placeholders})", values
            )
    conn.commit()
    return sha256_canonical(source_blob)


# ---------------------------------------------------------------------------
# Snapshot engine
# ---------------------------------------------------------------------------

def _segment_end_at(
    seg: sqlite3.Row, admitted_tickets: list[sqlite3.Row], bc: str
) -> tuple[str | None, int]:
    """返回（截止时点内可见的结束时间, 截止时分钟数）。

    结束端点只承认 ``seg_end_at <= business_cutoff`` 的票载区间；
    没有结束端点则视为开放段，时长 = 业务截止 - 段开始。
    """
    start = seg["started_at"]
    ends = [
        t["seg_end_at"]
        for t in admitted_tickets
        if t["segment_id"] == seg["segment_id"]
        and t["seg_end_at"]
        and t["seg_end_at"] <= bc
    ]
    if ends:
        end = max(ends)
        return end, minutes_between(end, start) or 0
    duration = minutes_between(bc, start)
    return None, max(duration or 0, 0)


def _segment_counterfactual_minutes(
    conn: sqlite3.Connection, segment_id: str, started_at: str, bc: str
) -> int:
    """忽略证据截止、仅按业务截止重算的段时长（用于“被排除在途”对照）。"""
    rows = conn.execute(
        "SELECT seg_end_at FROM tickets WHERE segment_id=? AND seg_end_at IS NOT NULL",
        (segment_id,),
    ).fetchall()
    ends = [r["seg_end_at"] for r in rows if r["seg_end_at"] <= bc]
    if ends:
        return minutes_between(max(ends), started_at) or 0
    return max(minutes_between(bc, started_at) or 0, 0)


def compute_release(conn: sqlite3.Connection, release: sqlite3.Row) -> dict[str, int]:
    rid = release["release_id"]
    bc = release["business_cutoff_at"]
    ec = release["evidence_cutoff_at"]
    signed = release["signed_at"]

    for table in ("snap_order_state", "snap_segment_state", "snap_ticket_usage"):
        conn.execute(f"DELETE FROM {table} WHERE release_id=?", (rid,))
    conn.execute("DELETE FROM snap_release_metrics WHERE release_id=?", (rid,))
    conn.execute("DELETE FROM release_manifest WHERE release_id=?", (rid,))

    all_tickets = conn.execute("SELECT * FROM tickets ORDER BY ticket_id").fetchall()
    all_orders = conn.execute("SELECT * FROM work_orders ORDER BY order_id").fetchall()
    all_segments = conn.execute("SELECT * FROM segments ORDER BY seq, segment_id").fetchall()
    commitments = {
        c["commitment_id"]: c
        for c in conn.execute("SELECT * FROM commitments").fetchall()
    }

    # ---- ticket usage / admission decisions -----------------------------
    usage_records: list[dict[str, Any]] = []
    for t in all_tickets:
        if t["evidence_at"] > ec:
            decision = "LATE_AFTER_EVIDENCE_CUTOFF"
            admitted = 0
        elif t["biz_at"] > bc:
            decision = "ADMITTED_FUTURE_BUSINESS"
            admitted = 1
        else:
            decision = "ADMITTED"
            admitted = 1
        used_for: list[str] = []
        if t["segment_id"]:
            used_for.append(f"segment:{t['segment_id']}")
        if t["status_value"]:
            used_for.append("order_state")
        if t["commitment_id"]:
            used_for.append(f"commitment:{t['commitment_id']}")
        if not used_for:
            used_for.append("ledger")
        for label in used_for:
            usage_records.append(
                {
                    "release_id": rid,
                    "ticket_id": t["ticket_id"],
                    "admitted": admitted,
                    "decision": decision,
                    "used_for": label,
                }
            )
            conn.execute(
                """INSERT INTO snap_ticket_usage
                   (release_id, ticket_id, admitted, decision, used_for)
                   VALUES (?, ?, ?, ?, ?)""",
                (rid, t["ticket_id"], admitted, decision, label),
            )

    # ---- segment snapshots ------------------------------------------------
    segment_snap: dict[str, dict[str, Any]] = {}
    for seg in all_segments:
        sid = seg["segment_id"]
        linked = [t for t in all_tickets if t["segment_id"] == sid]
        linked_ids = sorted(t["ticket_id"] for t in linked)
        admitted_linked = [t for t in linked if t["evidence_at"] <= ec]
        promise = commitments.get(seg["commitment_id"])
        promise_minutes = promise["promise_minutes"] if promise else None

        counterfactual = _segment_counterfactual_minutes(
            conn, sid, seg["started_at"], bc
        )

        if not admitted_linked:
            included = 0
            closed = 0
            included_minutes = 0
            reason = "NO_ADMITTED_EVIDENCE"
            supporting: list[str] = []
            end_at = None
            asof = counterfactual
        else:
            included = 1
            reason = None
            supporting = sorted(t["ticket_id"] for t in admitted_linked)
            end_at, included_minutes = _segment_end_at(seg, admitted_linked, bc)
            closed = 1 if end_at is not None else 0
            asof = included_minutes

        if promise_minutes is None:
            sla = "NA"
        elif closed:
            sla = "BREACH" if included_minutes > promise_minutes else "WITHIN_PROMISE"
        else:
            sla = "OPEN_BREACH" if included_minutes > promise_minutes else "OPEN_WITHIN_PROMISE"

        row = {
            "release_id": rid,
            "segment_id": sid,
            "order_id": seg["order_id"],
            "department_id": seg["department_id"],
            "included": included,
            "closed": closed,
            "asof_minutes": asof,
            "included_minutes": included_minutes,
            "promise_minutes": promise_minutes,
            "sla_result": sla,
            "supporting_ticket_ids": json.dumps(supporting, ensure_ascii=False),
            "linked_ticket_ids": json.dumps(linked_ids, ensure_ascii=False),
            "excluded_reason": reason,
        }
        row["row_digest"] = sha256_canonical({k: v for k, v in row.items() if k != "row_digest"})
        segment_snap[sid] = row
        conn.execute(
            """INSERT INTO snap_segment_state
               (release_id, segment_id, order_id, department_id, included, closed,
                asof_minutes, included_minutes, promise_minutes, sla_result,
                supporting_ticket_ids, linked_ticket_ids, excluded_reason, row_digest)
               VALUES (:release_id,:segment_id,:order_id,:department_id,:included,:closed,
                       :asof_minutes,:included_minutes,:promise_minutes,:sla_result,
                       :supporting_ticket_ids,:linked_ticket_ids,:excluded_reason,:row_digest)""",
            row,
        )

    # ---- order state ------------------------------------------------------
    order_snaps: list[dict[str, Any]] = []
    for order in all_orders:
        oid = order["order_id"]
        o_tickets = [t for t in all_tickets if t["order_id"] == oid]
        admitted_tickets = [t for t in o_tickets if t["evidence_at"] <= ec]
        admitted_ids = sorted(t["ticket_id"] for t in admitted_tickets)

        # 承诺票（部门级公示票）随段承诺进入采用清单
        commitment_ids = sorted(
            {
                seg["commitment_id"]
                for seg in all_segments
                if seg["order_id"] == oid
            }
        )
        for cid in commitment_ids:
            c = commitments.get(cid)
            if c and c["source_ticket_id"]:
                src = next(
                    (t for t in all_tickets if t["ticket_id"] == c["source_ticket_id"]),
                    None,
                )
                if src and src["evidence_at"] <= ec and src["ticket_id"] not in admitted_ids:
                    admitted_ids.append(src["ticket_id"])
        admitted_ids = sorted(set(admitted_ids))

        # 最新业务状态票（证据已收录 + 业务事实不晚于业务截止）
        status_facts = [
            t
            for t in admitted_tickets
            if t["status_value"] and t["biz_at"] <= bc
        ]
        latest = max(status_facts, key=lambda t: (t["biz_at"], t["ticket_id"])) if status_facts else None
        latest_status = latest["status_value"] if latest else None

        order_segments = [s for s in segment_snap.values() if s["order_id"] == oid]
        closed_minutes = sum(s["included_minutes"] for s in order_segments if s["closed"])
        open_minutes = sum(s["included_minutes"] for s in order_segments if not s["closed"] and s["included"])

        audit_admitted = any(
            t["ticket_kind"] == "AUDIT_PROOF"
            and t["status_value"] == "CLOSED"
            and t["evidence_at"] <= ec
            and t["biz_at"] <= bc
            for t in o_tickets
        )

        if latest_status == "CLOSED":
            if order["closure_audit_required"] and not audit_admitted:
                state_class = "CLOSED_PENDING_AUDIT"
            else:
                state_class = "TRUE_CLOSED"
        elif latest_status == "PENDING_AUDIT":
            state_class = "CLOSED_PENDING_AUDIT"
        elif latest_status in ("REOPENED", "IN_PROGRESS", "HANDLING"):
            state_class = "IN_TRANSIT"
        elif latest_status == "RECEIVED":
            state_class = "IN_TRANSIT" if open_minutes > 0 else "RECEIVED"
        else:
            state_class = "IN_TRANSIT" if open_minutes > 0 else (
                "RECEIVED" if admitted_tickets else "NOT_OPENED"
            )

        missing = None
        if state_class == "CLOSED_PENDING_AUDIT" and order["closure_audit_required"]:
            late_audits = [
                t["ticket_id"]
                for t in o_tickets
                if t["ticket_kind"] == "AUDIT_PROOF" and t["evidence_at"] > ec
            ]
            if late_audits:
                missing = "AUDIT_PROOF:" + ",".join(sorted(late_audits))
            else:
                missing = "AUDIT_PROOF"

        sla_flags = [s["sla_result"] for s in order_segments if s["included"]]
        if any(flag in ("BREACH", "OPEN_BREACH") for flag in sla_flags):
            sla_result = "BREACH"
        elif any(flag == "OPEN_WITHIN_PROMISE" for flag in sla_flags):
            sla_result = "IN_PROGRESS_WITHIN"
        elif sla_flags and all(flag == "WITHIN_PROMISE" for flag in sla_flags):
            sla_result = "WITHIN_PROMISE"
        else:
            sla_result = "NA"

        first_seg = next((g for g in all_segments if g["order_id"] == oid), None)
        promise_minutes = None
        if first_seg:
            c = commitments.get(first_seg["commitment_id"])
            promise_minutes = c["promise_minutes"] if c else None

        true_closed_minutes = closed_minutes if state_class == "TRUE_CLOSED" else 0

        row = {
            "release_id": rid,
            "order_id": oid,
            "department_id": order["department_id"],
            "state_class": state_class,
            "latest_status": latest_status,
            "closed_segment_minutes": closed_minutes,
            "open_segment_minutes": open_minutes,
            "true_closed_minutes": true_closed_minutes,
            "sla_result": sla_result,
            "promise_minutes": promise_minutes,
            "missing_closure_evidence": missing,
            "used_ticket_ids": json.dumps(admitted_ids, ensure_ascii=False),
            "used_commitment_ids": json.dumps(commitment_ids, ensure_ascii=False),
        }
        row["row_digest"] = sha256_canonical({k: v for k, v in row.items() if k != "row_digest"})
        order_snaps.append(row)
        conn.execute(
            """INSERT INTO snap_order_state
               (release_id, order_id, department_id, state_class, latest_status,
                closed_segment_minutes, open_segment_minutes, true_closed_minutes,
                sla_result, promise_minutes, missing_closure_evidence,
                used_ticket_ids, used_commitment_ids, row_digest)
               VALUES (:release_id,:order_id,:department_id,:state_class,:latest_status,
                       :closed_segment_minutes,:open_segment_minutes,:true_closed_minutes,
                       :sla_result,:promise_minutes,:missing_closure_evidence,
                       :used_ticket_ids,:used_commitment_ids,:row_digest)""",
            row,
        )

    # ---- release metrics + digest -----------------------------------------
    metric = conn.execute(
        """SELECT
             SUM(CASE WHEN state_class='TRUE_CLOSED' THEN 1 ELSE 0 END) tc_count,
             COALESCE(SUM(true_closed_minutes),0) tc_min,
             SUM(CASE WHEN state_class='CLOSED_PENDING_AUDIT' THEN 1 ELSE 0 END) pa_count,
             SUM(CASE WHEN state_class='IN_TRANSIT' THEN 1 ELSE 0 END) it_count,
             SUM(CASE WHEN state_class='NOT_OPENED' THEN 1 ELSE 0 END) no_count,
             COALESCE(SUM(open_segment_minutes),0) it_min
           FROM snap_order_state WHERE release_id=?""",
        (rid,),
    ).fetchone()
    excluded_minutes = conn.execute(
        "SELECT COALESCE(SUM(asof_minutes),0) FROM snap_segment_state "
        "WHERE release_id=? AND included=0 AND excluded_reason='NO_ADMITTED_EVIDENCE'",
        (rid,),
    ).fetchone()[0]
    late_count = conn.execute(
        "SELECT COUNT(*) FROM snap_ticket_usage WHERE release_id=? "
        "AND decision='LATE_AFTER_EVIDENCE_CUTOFF' AND used_for='ledger'",
        (rid,),
    ).fetchone()[0]
    # 上面的 usage 每个票至少一行；late 票的第一行 used_for 可能不是 ledger，
    # 用 ticket 去重计数更稳妥：
    late_count = conn.execute(
        "SELECT COUNT(DISTINCT ticket_id) FROM snap_ticket_usage "
        "WHERE release_id=? AND decision='LATE_AFTER_EVIDENCE_CUTOFF'",
        (rid,),
    ).fetchone()[0]

    digest = release_snapshot_digest(conn, rid)
    conn.execute(
        """INSERT INTO snap_release_metrics
           (release_id, release_code, business_cutoff_at, evidence_cutoff_at, signed_at,
            true_closed_order_count, true_closed_minutes, pending_audit_count,
            in_transit_order_count, not_opened_count, in_transit_minutes,
            excluded_segment_minutes, late_ticket_count, snapshot_digest)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            rid, release["release_code"], bc, ec, signed,
            metric["tc_count"] or 0, metric["tc_min"] or 0,
            metric["pa_count"] or 0, metric["it_count"] or 0,
            metric["no_count"] or 0, metric["it_min"] or 0,
            excluded_minutes, late_count, digest,
        ),
    )
    conn.commit()
    return {
        "release_id": rid,
        "order_rows": len(order_snaps),
        "segment_rows": len(segment_snap),
        "usage_rows": len(usage_records),
        "snapshot_digest": digest,
    }


def release_snapshot_digest(conn: sqlite3.Connection, release_id: str) -> str:
    """对某 release 的全部物化快照做规范摘要（旧版不变性的判定依据）。"""
    payload: dict[str, Any] = {"release_id": release_id}
    payload["orders"] = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM snap_order_state WHERE release_id=? ORDER BY order_id",
            (release_id,),
        ).fetchall()
    ]
    payload["segments"] = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM snap_segment_state WHERE release_id=? ORDER BY segment_id",
            (release_id,),
        ).fetchall()
    ]
    payload["usage"] = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM snap_ticket_usage WHERE release_id=? "
            "ORDER BY ticket_id, used_for",
            (release_id,),
        ).fetchall()
    ]
    return sha256_canonical(payload)


def refresh_manifest(conn: sqlite3.Connection, source_digest: str) -> list[dict[str, Any]]:
    reports = []
    for rel in conn.execute("SELECT * FROM releases ORDER BY business_cutoff_at, release_id").fetchall():
        rid = rel["release_id"]
        digest = release_snapshot_digest(conn, rid)
        counts = {
            "order_rows": conn.execute(
                "SELECT COUNT(*) FROM snap_order_state WHERE release_id=?", (rid,)
            ).fetchone()[0],
            "segment_rows": conn.execute(
                "SELECT COUNT(*) FROM snap_segment_state WHERE release_id=?", (rid,)
            ).fetchone()[0],
            "usage_rows": conn.execute(
                "SELECT COUNT(*) FROM snap_ticket_usage WHERE release_id=?", (rid,)
            ).fetchone()[0],
        }
        conn.execute(
            """INSERT INTO release_manifest
               (release_id, snapshot_digest, source_digest, order_rows, segment_rows,
                usage_rows, builder_id)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(release_id) DO UPDATE SET
                 snapshot_digest=excluded.snapshot_digest,
                 source_digest=excluded.source_digest,
                 order_rows=excluded.order_rows,
                 segment_rows=excluded.segment_rows,
                 usage_rows=excluded.usage_rows,
                 builder_id=excluded.builder_id""",
            (rid, digest, source_digest, counts["order_rows"], counts["segment_rows"],
             counts["usage_rows"], BUILDER_ID),
        )
        reports.append({"release_id": rid, "snapshot_digest": digest, **counts})
    conn.commit()
    return reports


def create_views(conn: sqlite3.Connection) -> None:
    conn.executescript(VIEWS_SQL)
    conn.commit()


# ---------------------------------------------------------------------------
# Build / recheck
# ---------------------------------------------------------------------------

def build_database(
    db_path: Path = DEFAULT_DB,
    source_dir: Path = SOURCE_DIR,
    department_filter: str | None = None,
) -> dict[str, Any]:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        target = Path(str(db_path) + suffix)
        if target.exists():
            target.unlink()
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
        source_digest = load_source_csvs(conn, source_dir, department_filter)
        release_rows = conn.execute(
            "SELECT * FROM releases ORDER BY business_cutoff_at, release_id"
        ).fetchall()
        release_reports = []
        for rel in release_rows:
            release_reports.append(compute_release(conn, rel))
        manifest = refresh_manifest(conn, source_digest)
        create_views(conn)
        conn.execute(
            "INSERT INTO build_meta(key,value) VALUES('builder_id',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (BUILDER_ID,),
        )
        conn.execute(
            "INSERT INTO build_meta(key,value) VALUES('source_digest',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (source_digest,),
        )
        conn.execute(
            "INSERT INTO build_meta(key,value) VALUES('department_filter',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (department_filter or "ALL",),
        )
        conn.commit()
        return {
            "db_path": str(db_path),
            "department_filter": department_filter,
            "source_digest": source_digest,
            "releases": release_reports,
            "manifest": manifest,
        }
    finally:
        conn.close()


def build_all() -> dict[str, Any]:
    report = build_database(DEFAULT_DB)
    SHARD_DIR.mkdir(parents=True, exist_ok=True)
    shard_reports = []
    for dept_id, name in (
        ("D01", "综合受理一部"),
        ("D02", "市场监管承办二部"),
        ("D03", "税务承办三部"),
    ):
        shard_path = SHARD_DIR / f"dept_{dept_id.lower()}.db"
        shard_report = build_database(shard_path, department_filter=dept_id)
        shard_reports.append(
            {"department_id": dept_id, "name": name, "db_path": str(shard_path),
             "digest": shard_report["source_digest"]}
        )
    report["shards"] = shard_reports
    (DATA_DIR / "build_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    return report


def apply_recheck(
    db_path: Path,
    review_csv: Path = REVIEW_DIR / "recheck_d01_20261210.csv",
    *,
    batch_id: str = "RV-20261210-D01",
    department_id: str = "D01",
    release_id: str = "REL-20261210-RECHECK-D01",
    release_code: str = "R4",
    label: str = "D01 局部复查版·同一业务时点",
    business_cutoff_at: str = "2026-12-02 12:00:00",
    evidence_cutoff_at: str = "2026-12-10 09:30:00",
    signed_at: str = "2026-12-10 09:30:00",
    note: str = "D01 局部复查追加证据后生成；仅新增 R4 快照，R1-R3 保持冻结",
) -> dict[str, Any]:
    """对既有库执行一次局部复查：追加复查票与新发布 R4，只物化 R4。"""
    conn = connect(db_path)
    try:
        before = {
            r["release_id"]: release_snapshot_digest(conn, r["release_id"])
            for r in conn.execute("SELECT release_id FROM releases").fetchall()
        }
        before_manifest = {
            r["release_id"]: r["snapshot_digest"]
            for r in conn.execute("SELECT release_id, snapshot_digest FROM release_manifest").fetchall()
        }

        # 幂等：清除同批次复查产物后重做
        conn.execute("DELETE FROM tickets WHERE batch_id=?", (batch_id,))
        conn.execute("DELETE FROM review_batches WHERE batch_id=?", (batch_id,))
        conn.execute("DELETE FROM snap_order_state WHERE release_id=?", (release_id,))
        conn.execute("DELETE FROM snap_segment_state WHERE release_id=?", (release_id,))
        conn.execute("DELETE FROM snap_ticket_usage WHERE release_id=?", (release_id,))
        conn.execute("DELETE FROM snap_release_metrics WHERE release_id=?", (release_id,))
        conn.execute("DELETE FROM release_manifest WHERE release_id=?", (release_id,))
        conn.execute("DELETE FROM releases WHERE release_id=?", (release_id,))

        rows = read_csv_rows(review_csv)
        columns = list(rows[0].keys())
        int_cols = INT_COLUMNS["tickets"]
        for row in rows:
            values = []
            for col in columns:
                raw = _norm(row.get(col))
                if raw is None:
                    values.append(None)
                elif col in int_cols:
                    values.append(int(raw))
                else:
                    values.append(raw)
            values.append(batch_id)
            placeholders = ",".join("?" for _ in columns + ["batch_id"])
            col_sql = ",".join(columns + ["batch_id"])
            conn.execute(
                f"INSERT INTO tickets ({col_sql}) VALUES ({placeholders})", values
            )

        conn.execute(
            """INSERT INTO review_batches
               (batch_id, department_id, source_file, applied_at_label, release_id, note)
               VALUES (?,?,?,?,?,?)""",
            (batch_id, department_id, str(review_csv.name), signed_at, release_id, note),
        )
        conn.execute(
            """INSERT INTO releases
               (release_id, release_code, label, period, business_cutoff_at,
                evidence_cutoff_at, signed_at, kind, supplement_of, note)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (release_id, release_code, label, "2026-W49-RECHECK", business_cutoff_at,
             evidence_cutoff_at, signed_at, "LOCAL_RECHECK",
             "REL-20261202-SUPP", note),
        )
        conn.commit()

        rel = conn.execute(
            "SELECT * FROM releases WHERE release_id=?", (release_id,)
        ).fetchone()
        compute_release(conn, rel)
        source_digest = conn.execute(
            "SELECT value FROM build_meta WHERE key='source_digest'"
        ).fetchone()
        refresh_manifest(conn, source_digest["value"] if source_digest else "")

        after_old = {
            rid: release_snapshot_digest(conn, rid)
            for rid in before
        }
        unchanged = {
            rid: (before[rid] == after_old[rid] == before_manifest.get(rid))
            for rid in before
        }
        report = {
            "batch_id": batch_id,
            "department_id": department_id,
            "new_release_id": release_id,
            "existing_release_digests_before": before,
            "existing_release_digests_after": after_old,
            "old_releases_unchanged": unchanged,
            "all_old_unchanged": all(unchanged.values()),
        }
        (db_path.parent / "recheck_report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        return report
    finally:
        conn.close()


def copy_database(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    for suffix in ("-wal", "-shm"):
        side = Path(str(src) + suffix)
        if side.exists():
            shutil.copy2(side, Path(str(dst) + suffix))
