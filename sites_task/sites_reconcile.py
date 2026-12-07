#!/usr/bin/env python3
"""GSB1109-PERSONAL-62853 — 同名 ``sites`` 来件换版重放与对账工具。

场景回顾
--------
两个轻量 SQLite 来件的文件名都叫 ``sites.sqlite``、表名都叫 ``sites``，
编号重叠、列顺序不同：

* 来源 A（North Grid）换版后**重排列顺序**：``A-1.0`` 为
  ``site_id, site_name, region, opened_at``；``A-2.0`` 变为
  ``region, site_name, site_id, opened_at, tier``。
* 来源 B（Central Yard）换版后**把旧站拆成两个分区**：``B-1.0`` 是
  每站一行的旧粒度（id/site/zone/capacity）；``B-2.0`` 变为分区粒度
  （partition_id, partition_code, parent_site_id, partition_name,
  zone_code, capacity），旧站 1 拆成 P1/P2（60+40=100，与旧容量一致）。

旧流程复用同名库 ``incident/sites.db`` 的 ``sites`` 表、按位置写入且
没有来源血缘，换版窗口内部分行对不回真实原行。

本工具用 sqlite-utils 的 ``Database.attach`` 附库查询核实**实际版次、
列映射、站点粒度**，把每份输入事实落到真实 ``rowid``；维度复用只在
证据充分时合并；每次重放是一个完整原子事务，部分失败整体回滚，不会
覆盖上一次已提交的对账指针。

子命令：``build`` / ``replay`` / ``verify`` / ``selfcheck`` / ``all``。
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import secrets
import shutil
import sqlite3
import sys
import tempfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

# 无论从哪个 cwd / 哪个解释器启动，都优先使用本仓库内的 sqlite_utils 源码。
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sqlite_utils import Database  # noqa: E402

TASK_ID = "GSB1109-PERSONAL-62853"
SCHEMA_VERSION = "1.0"


# ---------------------------------------------------------------------------
# 路径与确定性来件规格
# ---------------------------------------------------------------------------


def deliverable_paths(root: Path | str) -> dict[str, Path]:
    root = Path(root)
    deliv = root / "deliverables"
    results = deliv / "results"
    return {
        "root": root,
        "deliv": deliv,
        "inbox_a": deliv / "inbox_a" / "sites.sqlite",
        "inbox_b": deliv / "inbox_b" / "sites.sqlite",
        "hist_a": deliv / "editions" / "a" / "sites-v1.sqlite",
        "hist_b": deliv / "editions" / "b" / "sites-v1.sqlite",
        "incident": deliv / "incident" / "sites.db",
        "warehouse": results / "warehouse" / "sites_reconcile.db",
        "snap_before": results / "snapshots" / "before_swap.db",
        "snap_after": results / "snapshots" / "after_swap.db",
        "reports": results / "reports",
        "exports": results / "exports",
    }


EDITION_SPECS: list[dict] = [
    {
        "code": "A",
        "source_label": "North Grid Sites Feed",
        "edition_id": "A-1.0",
        "issued_at": "2026-11-18T08:00:00+08:00",
        "variant": "v1_columns_site_id_first",
        "grain": "site",
        "pk": "site_id",
        "path_key": "hist_a",
        "note": "换版前：列序 site_id, site_name, region, opened_at（站点粒度）",
        "columns": [
            ("site_id", "INTEGER"),
            ("site_name", "TEXT"),
            ("region", "TEXT"),
            ("opened_at", "TEXT"),
        ],
        "rows": [
            {"site_id": 1, "site_name": "North Gate", "region": "N", "opened_at": "2019-05-01"},
            {"site_id": 2, "site_name": "East Gate", "region": "E", "opened_at": "2020-03-14"},
            {"site_id": 3, "site_name": "West Gate", "region": "W", "opened_at": "2021-09-30"},
        ],
    },
    {
        "code": "A",
        "source_label": "North Grid Sites Feed",
        "edition_id": "A-2.0",
        "issued_at": "2026-12-01T10:30:00+08:00",
        "variant": "v2_columns_reordered_region_first",
        "grain": "site",
        "pk": "site_id",
        "path_key": "inbox_a",
        "note": "换版后：列顺序重排（region 提到首列，site_id 移到第 3 列），新增 tier 与 4 号站",
        "columns": [
            ("region", "TEXT"),
            ("site_name", "TEXT"),
            ("site_id", "INTEGER"),
            ("opened_at", "TEXT"),
            ("tier", "TEXT"),
        ],
        "rows": [
            {"region": "N", "site_name": "North Gate", "site_id": 1, "opened_at": "2019-05-01", "tier": "A"},
            {"region": "E", "site_name": "East Gate", "site_id": 2, "opened_at": "2020-03-14", "tier": "A"},
            {"region": "W", "site_name": "West Gate", "site_id": 3, "opened_at": "2021-09-30", "tier": "B"},
            {"region": "S", "site_name": "South Gate", "site_id": 4, "opened_at": "2023-02-11", "tier": "B"},
        ],
    },
    {
        "code": "B",
        "source_label": "Central Yard Sites Feed",
        "edition_id": "B-1.0",
        "issued_at": "2026-11-19T09:00:00+08:00",
        "variant": "v1_coarse_one_row_per_site",
        "grain": "site",
        "pk": "id",
        "path_key": "hist_b",
        "note": "换版前：旧站粒度，每站一行（id, site, zone, capacity）",
        "columns": [
            ("id", "INTEGER"),
            ("site", "TEXT"),
            ("zone", "TEXT"),
            ("capacity", "INTEGER"),
        ],
        "rows": [
            {"id": 1, "site": "Central Station", "zone": "Z-CENTRAL", "capacity": 100},
            {"id": 2, "site": "Riverside Depot", "zone": "Z-RIVER", "capacity": 40},
        ],
    },
    {
        "code": "B",
        "source_label": "Central Yard Sites Feed",
        "edition_id": "B-2.0",
        "issued_at": "2026-12-01T11:00:00+08:00",
        "variant": "v2_split_old_site_into_partitions",
        "grain": "site_partition",
        "pk": "partition_id",
        "path_key": "inbox_b",
        "note": "换版后：旧站 1 拆为 P1/P2 两分区（60+40=100），旧站 2 保留 MAIN 单分区",
        "columns": [
            ("partition_id", "INTEGER"),
            ("partition_code", "TEXT"),
            ("parent_site_id", "INTEGER"),
            ("partition_name", "TEXT"),
            ("zone_code", "TEXT"),
            ("capacity", "INTEGER"),
        ],
        "rows": [
            {"partition_id": 101, "partition_code": "P1", "parent_site_id": 1,
             "partition_name": "Central Station / North Hall", "zone_code": "Z-CENTRAL", "capacity": 60},
            {"partition_id": 102, "partition_code": "P2", "parent_site_id": 1,
             "partition_name": "Central Station / South Hall", "zone_code": "Z-CENTRAL", "capacity": 40},
            {"partition_id": 201, "partition_code": "MAIN", "parent_site_id": 2,
             "partition_name": "Riverside Depot", "zone_code": "Z-RIVER", "capacity": 40},
        ],
    },
]

# 列名 -> 规范字段 的证据字典（按粒度区分）。映射一律按名字，绝不按位置猜义。
CANONICAL_ALIASES: dict[str, dict[str, set[str]]] = {
    "site": {
        "site_key": {"site_id", "id"},
        "site_name": {"site_name", "site"},
        "region": {"region", "zone"},
        "opened_at": {"opened_at", "opened_date"},
        "tier": {"tier", "grade"},
        "capacity": {"capacity", "cap"},
    },
    "site_partition": {
        "partition_key": {"partition_id"},
        "partition_code": {"partition_code", "part_code"},
        "parent_site_id": {"parent_site_id", "parent_id"},
        "partition_name": {"partition_name", "part_name"},
        "zone_code": {"zone_code", "zone"},
        "capacity": {"capacity", "cap"},
    },
}


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def norm(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "1" if value else "0"
    return str(value)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(Path(path).read_bytes())


def json_dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def md_table(rows: list[dict], columns: list[str] | None = None, limit: int | None = None) -> str:
    if not rows:
        return "（无记录）\n"
    cols = columns or list(rows[0].keys())
    shown = rows if limit is None else rows[:limit]
    out = ["| " + " | ".join(cols) + " |", "| " + " | ".join(["---"] * len(cols)) + " |"]
    for row in shown:
        cells = []
        for col in cols:
            text = row.get(col, "")
            if isinstance(text, (dict, list)):
                text = json_dumps(text)
            text = str(text if text is not None else "").replace("\n", " ").replace("|", "\\|")
            cells.append(text)
        out.append("| " + " | ".join(cells) + " |")
    if limit is not None and len(rows) > limit:
        out.append(f"\n_仅显示前 {limit} 行，共 {len(rows)} 行。_")
    return "\n".join(out) + "\n"


def backup_database(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    source = sqlite3.connect(str(src))
    target = sqlite3.connect(str(dst))
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()


def export_csv(db_path: Path, sql: str, out_path: Path, params: tuple = ()) -> int:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()
    with open(out_path, "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        if rows:
            writer.writerow(list(rows[0].keys()))
            for row in rows:
                writer.writerow([row[key] for key in row.keys()])
    return len(rows)


# ---------------------------------------------------------------------------
# 1) 生成两个轻量来件 + 换版前版本 + 事故现场同名库
# ---------------------------------------------------------------------------


def build_source_db(path: Path, spec: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(str(path))
    try:
        col_defs = [
            f'"{name}" {dtype}' + (" PRIMARY KEY" if name == spec["pk"] else "")
            for name, dtype in spec["columns"]
        ]
        conn.executescript(
            """
            CREATE TABLE _source_manifest (
                source_code TEXT PRIMARY KEY,
                source_name TEXT NOT NULL,
                edition_id TEXT NOT NULL,
                issued_at TEXT NOT NULL,
                schema_variant TEXT NOT NULL,
                grain TEXT NOT NULL,
                pk_column TEXT NOT NULL,
                note TEXT
            );
            CREATE TABLE sites (
            """
            + ",\n  ".join(col_defs)
            + "\n);"
        )
        conn.execute(
            "INSERT INTO _source_manifest "
            "(source_code, source_name, edition_id, issued_at, schema_variant, grain, pk_column, note) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                spec["code"], spec["source_label"], spec["edition_id"], spec["issued_at"],
                spec["variant"], spec["grain"], spec["pk"], spec["note"],
            ),
        )
        col_names = [name for name, _ in spec["columns"]]
        placeholders = ", ".join("?" for _ in col_names)
        conn.executemany(
            f'INSERT INTO sites ({", ".join(col_names)}) VALUES ({placeholders})',
            [tuple(row[name] for name in col_names) for row in spec["rows"]],
        )
        conn.commit()
    finally:
        conn.close()


def _pad6(seq: list) -> list:
    return [norm(v) for v in seq] + [None] * (6 - len(seq))


def build_incident_db(path: Path, specs_by_edition: dict[str, dict]) -> None:
    """构造被复用的同名库 ``incident/sites.db``（事故现场）。

    旧导入器把两个来源的 ``sites`` 按 SELECT * 的列序位置写进同一张
    宽松槽位表，且没有来源/版次血缘；换版窗口里还按缓存的旧列序写入。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            p.unlink()
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(
            """
            CREATE TABLE sites (
                legacy_rowid INTEGER PRIMARY KEY,
                v0 TEXT, v1 TEXT, v2 TEXT, v3 TEXT, v4 TEXT, v5 TEXT,
                job_tag TEXT
            );
            CREATE TABLE _legacy_job_log (
                job_id TEXT PRIMARY KEY,
                started_at TEXT,
                finished_at TEXT,
                source_logical_path TEXT,
                observed_edition TEXT,
                status TEXT,
                rows_written INTEGER,
                note TEXT
            );
            """
        )
        a1 = specs_by_edition["A-1.0"]
        b1 = specs_by_edition["B-1.0"]
        a2 = specs_by_edition["A-2.0"]
        b2 = specs_by_edition["B-2.0"]
        legacy_rows: list[tuple] = []
        lid = 0

        def add(values: list, tag: str) -> None:
            nonlocal lid
            lid += 1
            legacy_rows.append((lid, *_pad6(values), tag))

        # J1：窗口开始时 A 还是 A-1.0，按其原始列序位置写入 3 行。
        for row in a1["rows"]:
            add([row[name] for name, _ in a1["columns"]], "legacy-job-01@A-1.0")
        # J2：B 还是 B-1.0 粗粒度，按其列序位置写入 2 行（裸编号 1/2 与 A 重叠）。
        for row in b1["rows"]:
            add([row[name] for name, _ in b1["columns"]], "legacy-job-02@B-1.0")
        # J3：A 已换 A-2.0（列重排），但旧映射缓存仍是 A-1.0 列序，
        #     于是新值被按旧槽位顺序写入 —— 内容可追但语义槽位错位。
        cached_a_layout = ["site_id", "site_name", "region", "opened_at", "tier"]
        for row in a2["rows"][:3]:
            add([row[name] for name in cached_a_layout], "legacy-job-03@A-2.0(cached-A-1.0-layout)")
        # J4：B 已换 B-2.0 拆分版，6 列按新列序位置写入 3 个分区行。
        for row in b2["rows"]:
            add([row[name] for name, _ in b2["columns"]], "legacy-job-04@B-2.0")
        # J5：一次中断的局部写入，来自未交付的瞬时来件，任何真实版次都对不上。
        add(["77", "Ghost Yard", "Z-UNKNOWN", "9", None, None], "legacy-job-05@partial-unknown")

        conn.executemany(
            "INSERT INTO sites (legacy_rowid, v0,v1,v2,v3,v4,v5, job_tag) "
            "VALUES (?, ?,?,?,?,?,?, ?)",
            legacy_rows,
        )
        conn.executemany(
            "INSERT INTO _legacy_job_log "
            "(job_id, started_at, finished_at, source_logical_path, observed_edition, "
            "status, rows_written, note) VALUES (?,?,?,?,?,?,?,?)",
            [
                ("legacy-job-01", "2026-11-20T08:05:00+08:00", "2026-11-20T08:06:00+08:00",
                 "drop-a/sites.sqlite", "A-1.0", "committed", 3,
                 "复用同名库 sites.db / 同名表 sites，按位置写入，无血缘"),
                ("legacy-job-02", "2026-11-20T08:10:00+08:00", "2026-11-20T08:11:00+08:00",
                 "drop-b/sites.sqlite", "B-1.0", "committed", 2,
                 "两个来件都叫 sites；裸编号 1/2 重叠，写入同一张 sites 表"),
                ("legacy-job-03", "2026-12-01T10:35:00+08:00", "2026-12-01T10:36:00+08:00",
                 "drop-a/sites.sqlite", "A-2.0", "committed", 3,
                 "导入窗口内 A 已换版（列重排）；列映射仍用旧顺序，槽位错位"),
                ("legacy-job-04", "2026-12-01T11:05:00+08:00", "2026-12-01T11:07:00+08:00",
                 "drop-b/sites.sqlite", "B-2.0", "committed", 3,
                 "B 换版为分区粒度；旧库无分区父引用结构"),
                ("legacy-job-05", "2026-12-01T11:20:00+08:00", "2026-12-01T11:21:00+08:00",
                 "drop-unknown/sites.sqlite", "unknown-transient", "partial", 1,
                 "导入中途失败且旧导入器非原子，留下 1 行无来源记录"),
            ],
        )
        conn.commit()
    finally:
        conn.close()


def build_deliverables(root: Path | str) -> dict:
    paths = deliverable_paths(root)
    for key in ("inbox_a", "inbox_b", "hist_a", "hist_b", "incident", "warehouse",
                "snap_before", "snap_after", "reports", "exports"):
        p = paths[key]
        if key in ("reports", "exports"):
            p.mkdir(parents=True, exist_ok=True)
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
    specs_by_edition = {spec["edition_id"]: spec for spec in EDITION_SPECS}
    for spec in EDITION_SPECS:
        build_source_db(paths[spec["path_key"]], spec)
    build_incident_db(paths["incident"], specs_by_edition)
    return {"paths": paths, "files": [str(paths[k]) for k in
            ("inbox_a", "inbox_b", "hist_a", "hist_b", "incident")]}


# ---------------------------------------------------------------------------
# 2) 仓库 schema 与附库核实
# ---------------------------------------------------------------------------

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS task_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS run (
    run_id TEXT PRIMARY KEY,
    phase TEXT NOT NULL,
    label TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS source_version (
    run_id TEXT NOT NULL REFERENCES run(run_id),
    source_code TEXT NOT NULL,
    source_label TEXT NOT NULL,
    edition_id TEXT NOT NULL,
    issued_at TEXT,
    schema_variant TEXT,
    grain TEXT NOT NULL,
    pk_column TEXT,
    source_path TEXT NOT NULL,
    file_sha256 TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    column_signature TEXT NOT NULL,
    column_order_json TEXT NOT NULL,
    row_count INTEGER NOT NULL,
    observed_at TEXT NOT NULL,
    PRIMARY KEY (run_id, source_code)
);

CREATE TABLE IF NOT EXISTS column_mapping (
    run_id TEXT NOT NULL,
    source_code TEXT NOT NULL,
    source_ordinal INTEGER NOT NULL,
    source_column TEXT NOT NULL,
    source_type TEXT,
    canonical_field TEXT,
    match_method TEXT NOT NULL,
    mapping_note TEXT,
    PRIMARY KEY (run_id, source_code, source_ordinal)
);

CREATE TABLE IF NOT EXISTS dim_site (
    dim_key TEXT PRIMARY KEY,
    source_code TEXT NOT NULL,
    source_site_id TEXT NOT NULL,
    site_name TEXT,
    region TEXT,
    opened_at TEXT,
    tier TEXT,
    capacity INTEGER,
    grain TEXT NOT NULL DEFAULT 'site',
    partition_capacity_sum INTEGER,
    evidence_note TEXT,
    first_run_id TEXT NOT NULL,
    last_verified_run_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dim_partition (
    dim_key TEXT PRIMARY KEY,
    source_code TEXT NOT NULL,
    source_partition_id TEXT NOT NULL,
    parent_site_key TEXT NOT NULL,
    parent_site_id TEXT NOT NULL,
    partition_code TEXT,
    partition_name TEXT,
    zone_code TEXT,
    capacity INTEGER,
    first_run_id TEXT NOT NULL,
    last_verified_run_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dimension_decision (
    decision_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    target_table TEXT NOT NULL,
    dim_key TEXT NOT NULL,
    decision TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    prior_run_id TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lineage (
    lineage_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    dim_table TEXT NOT NULL,
    dim_key TEXT NOT NULL,
    source_code TEXT NOT NULL,
    edition_id TEXT NOT NULL,
    source_path TEXT NOT NULL,
    source_table TEXT NOT NULL DEFAULT 'sites',
    source_rowid INTEGER NOT NULL,
    source_pk_json TEXT,
    source_values_json TEXT,
    role TEXT NOT NULL,
    payload_hash TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS run_append (
    append_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    target_table TEXT NOT NULL,
    dim_key TEXT NOT NULL,
    action TEXT NOT NULL,
    detail TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pending_ref (
    ref_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    ref_type TEXT NOT NULL,
    subject TEXT NOT NULL,
    ref_key TEXT,
    evidence_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    confidence TEXT,
    note TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS legacy_trace (
    trace_id INTEGER PRIMARY KEY AUTOINCREMENT,
    legacy_rowid INTEGER NOT NULL,
    job_tag TEXT,
    legacy_values_json TEXT NOT NULL,
    match_kind TEXT NOT NULL,
    matched_source_code TEXT,
    matched_edition_id TEXT,
    matched_source_rowid INTEGER,
    candidate_json TEXT,
    trace_run_id TEXT NOT NULL,
    UNIQUE (trace_run_id, legacy_rowid)
);

CREATE TABLE IF NOT EXISTS reconciliation_version (
    recon_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    phase TEXT NOT NULL,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL,
    dim_site_count INTEGER,
    dim_partition_count INTEGER,
    open_pending_count INTEGER,
    lineage_count INTEGER,
    checksum TEXT
);

CREATE TABLE IF NOT EXISTS current_reconciliation (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    recon_id TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_lineage_dim ON lineage(dim_table, dim_key);
CREATE INDEX IF NOT EXISTS idx_lineage_run ON lineage(run_id);
CREATE INDEX IF NOT EXISTS idx_append_run ON run_append(run_id);
CREATE INDEX IF NOT EXISTS idx_pending_status ON pending_ref(status);
CREATE INDEX IF NOT EXISTS idx_pending_run ON pending_ref(run_id);
CREATE INDEX IF NOT EXISTS idx_decision_run ON dimension_decision(run_id);
CREATE INDEX IF NOT EXISTS idx_legacy_run ON legacy_trace(trace_run_id);

CREATE VIEW IF NOT EXISTS v_run_versions AS
SELECT r.run_id, r.phase, r.label, r.started_at, r.status,
       v.source_code, v.edition_id, v.grain, v.source_path,
       v.file_sha256, v.payload_sha256, v.column_order_json, v.row_count
FROM run r JOIN source_version v ON v.run_id = r.run_id;

CREATE VIEW IF NOT EXISTS v_appended_dims AS
SELECT run_id, target_table, dim_key, action, detail, created_at
FROM run_append WHERE action = 'appended';

CREATE VIEW IF NOT EXISTS v_pending_open AS
SELECT ref_id, run_id, ref_type, subject, ref_key, evidence_json,
       confidence, note, created_at
FROM pending_ref WHERE status = 'open';

CREATE VIEW IF NOT EXISTS v_lineage_trace AS
SELECT l.dim_table, l.dim_key, l.run_id, l.source_code, l.edition_id,
       l.source_path, l.source_rowid, l.role, l.source_values_json,
       v.column_order_json AS edition_column_order
FROM lineage l
LEFT JOIN source_version v
  ON v.run_id = l.run_id AND v.source_code = l.source_code;
"""


def init_warehouse(path: Path) -> Database:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = Database(path)
    db.executescript(SCHEMA_SQL)
    return db


def inspect_source(db: Database, alias: str, path: Path, code_hint: str) -> dict:
    """通过已附库的 alias 核实真实版次、列序、粒度与每一行的真实 rowid。"""
    pragma_rows = db.execute(f"PRAGMA {alias}.table_info(sites)").fetchall()
    columns = [
        {
            "ordinal": int(row[0]),
            "name": str(row[1]),
            "type": str(row[2] or ""),
            "notnull": bool(row[3]),
            "pk": int(row[5] or 0),
        }
        for row in pragma_rows
    ]
    if not columns:
        raise RuntimeError(f"附库 {alias} ({path}) 中找不到 sites 表")
    try:
        manifest_rows = list(db.query(f"SELECT * FROM {alias}._source_manifest"))
    except sqlite3.OperationalError:
        # 事故现场库（legacy）只有 sites 与作业日志，没有来源清单表。
        manifest_rows = []
    manifest = manifest_rows[0] if manifest_rows else {}
    rows = list(db.query(f"SELECT rowid AS _src_rowid, * FROM {alias}.sites ORDER BY rowid"))
    column_order = [c["name"] for c in columns]
    payload = [
        {
            "rowid": row["_src_rowid"],
            "values": {col["name"]: row.get(col["name"]) for col in columns},
        }
        for row in rows
    ]
    payload_hash = sha256_bytes(json_dumps(payload).encode("utf-8"))
    signature = sha256_bytes(json_dumps(
        [{"ordinal": c["ordinal"], "name": c["name"], "type": c["type"]} for c in columns]
    ).encode("utf-8"))
    grain = manifest.get("grain") or (
        "site_partition" if "parent_site_id" in column_order else "site"
    )
    return {
        "code": manifest.get("source_code") or code_hint,
        "alias": alias,
        "path": str(Path(path).resolve()),
        "source_label": manifest.get("source_name") or code_hint,
        "edition_id": manifest.get("edition_id") or "unknown-edition",
        "issued_at": manifest.get("issued_at"),
        "schema_variant": manifest.get("schema_variant"),
        "grain": grain,
        "pk_column": manifest.get("pk_column")
        or next((c["name"] for c in columns if c["pk"]), columns[0]["name"]),
        "note": manifest.get("note"),
        "columns": columns,
        "column_order": column_order,
        "column_signature": signature,
        "rows": rows,
        "row_count": len(rows),
        "file_sha256": sha256_file(Path(path)),
        "payload_sha256": payload_hash,
        "observed_at": now_iso(),
    }


def map_columns(obs: dict, prior_order: list[str] | None) -> list[dict]:
    """按列名（含别名字典）映射到规范字段，并记录与上一版的序号变化。"""
    aliases = CANONICAL_ALIASES[obs["grain"]]
    mappings = []
    for col in obs["columns"]:
        lname = col["name"].lower()
        canonical = None
        method = "unmapped"
        for field, names in aliases.items():
            if lname == field:
                canonical, method = field, "canonical_name"
                break
            if lname in names:
                canonical, method = field, "name_alias_dictionary"
                break
        notes = []
        if prior_order and col["name"] in prior_order:
            prior_idx = prior_order.index(col["name"])
            delta = col["ordinal"] - prior_idx
            notes.append(f"列序 {prior_idx + 1} -> {col['ordinal'] + 1}（delta {delta:+d}）")
        elif prior_order:
            notes.append("本版新增列")
        mappings.append({
            "source_ordinal": col["ordinal"],
            "source_column": col["name"],
            "source_type": col["type"],
            "canonical_field": canonical,
            "match_method": method if canonical else "UNMAPPED",
            "mapping_note": "；".join(notes),
        })
    return mappings


# ---------------------------------------------------------------------------
# 3) 原子重放：规划 + 一次性提交
# ---------------------------------------------------------------------------


def _insert_lineage(plan_lines, run_id, dim_table, dim_key, obs, row, role, extra_values=None):
    values = extra_values if extra_values is not None else {
        c["name"]: row.get(c["name"]) for c in obs["columns"]
    }
    plan_lines.append({
        "run_id": run_id,
        "dim_table": dim_table,
        "dim_key": dim_key,
        "source_code": obs["code"],
        "edition_id": obs["edition_id"],
        "source_path": obs["path"],
        "source_table": "sites",
        "source_rowid": int(row["_src_rowid"]),
        "source_pk_json": json_dumps({obs["pk_column"]: values.get(obs["pk_column"])}),
        "source_values_json": json_dumps(values),
        "role": role,
        "payload_hash": obs["payload_sha256"],
        "created_at": now_iso(),
    })


def run_phase(
    warehouse_path: Path | str,
    phase: str,
    primaries: list[tuple[str, Path | str]],
    forensic: list[tuple[str, Path | str]] | None = None,
    label: str = "",
    inject_failure: bool = False,
    run_id: str | None = None,
) -> dict:
    """对一个阶段执行一次完整、原子的对账重放。

    ``primaries`` 是本次真正使用并登记为“实际版本”的来源；
    ``forensic`` 仅用于取证（换版前版本 / 事故同名库），不登记为本次版本。
    任何异常都会让整个事务回滚，上一次已提交的对账指针保持不变。
    """
    warehouse_path = Path(warehouse_path)
    db = Database(warehouse_path)
    plan = {
        "run": None, "versions": [], "mappings": [], "site_ops": [],
        "partition_ops": [], "rollup_ops": [], "decisions": [], "lineage": [],
        "appends": [], "pending": [], "legacy_traces": [],
    }
    try:
        db.executescript(SCHEMA_SQL)  # 幂等建表；不在事务中时自动提交

        started_at = now_iso()
        run_id = run_id or (
            f"RUN-{phase.upper()}-{datetime.now().strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(2)}"
        )
        plan["run"] = {
            "run_id": run_id, "phase": phase, "label": label or phase,
            "started_at": started_at, "finished_at": None, "status": "committed",
        }

        # --- 附库核实：本次真正使用的两份版本 -----------------------------
        observations: dict[str, dict] = {}
        for code, path in primaries:
            alias = f"feed_{code.lower()}"
            db.attach(alias, Path(path))
            observations[code] = inspect_source(db, alias, Path(path), code)

        forensic_obs: dict[str, dict] = {}
        legacy_obs = None
        for alias, path in (forensic or []):
            db.attach(alias, Path(path))
            obs = inspect_source(db, alias, Path(path), alias)
            forensic_obs[alias] = obs
            if alias == "legacy":
                legacy_obs = obs

        # 上一版列序（来自已提交的最近一次同来源记录），用于重排证据。
        prior_orders: dict[str, list[str]] = {}
        for code in observations:
            prow = next(
                db.query(
                    "SELECT column_order_json FROM source_version "
                    "WHERE source_code = ? ORDER BY rowid DESC LIMIT 1",
                    (code,),
                ),
                None,
            )
            if prow:
                prior_orders[code] = json.loads(prow["column_order_json"])

        mappings_by_code: dict[str, list[dict]] = {}
        for code, obs in observations.items():
            maps = map_columns(obs, prior_orders.get(code))
            mappings_by_code[code] = maps
            plan["mappings"].extend(
                {**m, "run_id": run_id, "source_code": code} for m in maps
            )
            plan["versions"].append({
                "run_id": run_id,
                "source_code": code,
                "source_label": obs["source_label"],
                "edition_id": obs["edition_id"],
                "issued_at": obs["issued_at"],
                "schema_variant": obs["schema_variant"],
                "grain": obs["grain"],
                "pk_column": obs["pk_column"],
                "source_path": obs["path"],
                "file_sha256": obs["file_sha256"],
                "payload_sha256": obs["payload_sha256"],
                "column_signature": obs["column_signature"],
                "column_order_json": json_dumps(obs["column_order"]),
                "row_count": obs["row_count"],
                "observed_at": obs["observed_at"],
            })

        # --- 逐行规范化 + 维度复用证据门 ----------------------------------
        id_identity: dict[str, dict[str, dict]] = {}
        rollup_agg: dict[str, dict] = {}

        def add_pending(ref_type, subject, evidence, confidence="medium", note="", ref_key=None):
            plan["pending"].append({
                "run_id": run_id, "ref_type": ref_type, "subject": subject,
                "ref_key": ref_key, "evidence_json": json_dumps(evidence),
                "status": "open", "confidence": confidence, "note": note,
                "created_at": now_iso(),
            })

        for code, obs in observations.items():
            field_col = {
                m["canonical_field"]: m["source_column"]
                for m in mappings_by_code[code] if m["canonical_field"]
            }
            id_identity.setdefault(code, {})

            if obs["grain"] == "site":
                for row in obs["rows"]:
                    values = {field: row[col] for field, col in field_col.items()}
                    site_id = str(values["site_key"])
                    dim_key = f"{code}:{site_id}"
                    existing = next(
                        db.query("SELECT * FROM dim_site WHERE dim_key = ?", (dim_key,)), None
                    )
                    op = {
                        "dim_key": dim_key, "code": code, "site_id": site_id,
                        "site_name": values.get("site_name"),
                        "region": values.get("region"),
                        "opened_at": values.get("opened_at"),
                        "tier": values.get("tier"),
                        "capacity": values.get("capacity"),
                        "obs": obs, "row": row, "values": values,
                        "existing": dict(existing) if existing else None,
                    }
                    _decide_site_op(plan, op, run_id, now_iso())
                    plan["site_ops"].append(op)
                    id_identity[code][site_id] = {
                        "dim_key": dim_key, "site_name": op["site_name"],
                        "region": op["region"], "capacity": op["capacity"],
                    }
                    _insert_lineage(plan["lineage"], run_id, "dim_site", dim_key,
                                    obs, row, "primary")

            elif obs["grain"] == "site_partition":
                for row in obs["rows"]:
                    values = {field: row[col] for field, col in field_col.items()}
                    parent_id = str(values["parent_site_id"])
                    code_part = str(values["partition_code"])
                    parent_key = f"{code}:{parent_id}"
                    dim_key = f"{code}:{parent_id}:{code_part}"
                    existing = next(
                        db.query("SELECT * FROM dim_partition WHERE dim_key = ?", (dim_key,)), None
                    )
                    parent_existing = next(
                        db.query("SELECT * FROM dim_site WHERE dim_key = ?", (parent_key,)), None
                    )
                    op = {
                        "dim_key": dim_key, "code": code,
                        "partition_id": str(values["partition_key"]),
                        "parent_site_key": parent_key, "parent_site_id": parent_id,
                        "partition_code": code_part,
                        "partition_name": values.get("partition_name"),
                        "zone_code": values.get("zone_code"),
                        "capacity": values.get("capacity"),
                        "obs": obs, "row": row, "values": values,
                        "existing": dict(existing) if existing else None,
                        "parent_existing": dict(parent_existing) if parent_existing else None,
                    }
                    _decide_partition_op(plan, op, run_id, now_iso())
                    plan["partition_ops"].append(op)
                    _insert_lineage(plan["lineage"], run_id, "dim_partition", dim_key,
                                    obs, row, "primary")
                    # 分区行同时作为父站点事实的 rollup 证据（真实原行可追）。
                    _insert_lineage(plan["lineage"], run_id, "dim_site", parent_key,
                                    obs, row, "rollup_component",
                                    extra_values=values)
                    agg = rollup_agg.setdefault(parent_key, {
                        "code": code, "parent_id": parent_id,
                        "sum_capacity": 0, "zones": set(), "names": [], "components": [],
                        "parent_existing": dict(parent_existing) if parent_existing else None,
                    })
                    agg["sum_capacity"] += int(values.get("capacity") or 0)
                    if values.get("zone_code") is not None:
                        agg["zones"].add(str(values["zone_code"]))
                    agg["names"].append(values.get("partition_name"))
                    agg["components"].append({
                        "partition_dim_key": dim_key,
                        "source_rowid": int(row["_src_rowid"]),
                        "partition_code": code_part,
                        "capacity": values.get("capacity"),
                        "zone_code": values.get("zone_code"),
                        "partition_name": values.get("partition_name"),
                    })
                    if parent_existing:
                        id_identity[code][parent_id] = {
                            "dim_key": parent_key,
                            "site_name": parent_existing["site_name"],
                            "region": parent_existing["region"],
                            "capacity": parent_existing["capacity"],
                        }

                # 拆分粒度 -> 父站点维度的证据合并门：容量守恒 + 区域一致 + 名称前缀。
                for parent_key, agg in rollup_agg.items():
                    _evaluate_rollup(plan, parent_key, agg, run_id, now_iso(), add_pending)

        # --- 跨来源裸编号重叠：只登记待核对，绝不跨来源合并 ---------------
        codes = list(id_identity.keys())
        for i, code1 in enumerate(codes):
            for code2 in codes[i + 1:]:
                overlap = set(id_identity[code1]) & set(id_identity[code2])
                for site_id in sorted(overlap, key=lambda x: (not str(x).isdigit(), int(x) if str(x).isdigit() else 0)):
                    a = id_identity[code1][site_id]
                    b = id_identity[code2][site_id]
                    evidence = {
                        "overlapping_numeric_id": site_id,
                        "by_source": {code1: a, code2: b},
                        "rule": "维度自然键为 (source_code, source_site_id)；裸编号重叠不构成同一站点",
                        "question": "两个来源的同号站点是否为同一真实站点？需业务确认后再决定是否身份归并",
                    }
                    add_pending(
                        "cross_source_id_overlap",
                        f"来源 {code1} 与 {code2} 的 sites 编号 {site_id} 重叠",
                        evidence, confidence="high",
                        note="证据足以确认编号碰撞；不足以确认实体同一，故不合并维度",
                        ref_key=f"{code1}:{site_id} <-> {code2}:{site_id}",
                    )

        # --- 事故同名库逐行取证（附库 + 全部四个版次候选） ----------------
        if legacy_obs is not None and "legacy" in forensic_obs:
            candidate_obs = list(observations.values()) + [
                o for alias, o in forensic_obs.items() if alias != "legacy"
            ]
            legacy_rows = list(db.query(
                "SELECT legacy_rowid, job_tag, v0, v1, v2, v3, v4, v5 "
                "FROM legacy.sites ORDER BY legacy_rowid"
            ))
            for lr in legacy_rows:
                trace = _trace_legacy_row(lr, candidate_obs, run_id)
                plan["legacy_traces"].append(trace)
                if trace["match_kind"] == "none":
                    add_pending(
                        "legacy_unresolved",
                        f"事故库 legacy_rowid={trace['legacy_rowid']} 对不回任何真实原行",
                        {"legacy_values": trace["legacy_values"], "job_tag": trace["job_tag"]},
                        confidence="high",
                        note="旧非原子导入留下的无来源行，需人工核对后隔离或补证",
                        ref_key=f"legacy_rowid={trace['legacy_rowid']}",
                    )
                elif trace["match_kind"] == "value_set_reorder":
                    best = trace["candidate_json"][0] if trace["candidate_json"] else {}
                    add_pending(
                        "legacy_reorder_misaligned",
                        f"事故库 legacy_rowid={trace['legacy_rowid']} 内容可追但列槽位错位",
                        {"legacy_values": trace["legacy_values"],
                         "best_candidate": best, "all_candidates": trace["candidate_json"]},
                        confidence="medium",
                        note="值集合与新版一致但顺序符合旧列序（换版窗口缓存映射）；语义槽位需人工核对",
                        ref_key=f"legacy_rowid={trace['legacy_rowid']} -> "
                                f"{trace['matched_source_code']}/{trace['matched_edition_id']}#rowid"
                                f"{trace['matched_source_rowid']}",
                    )
                elif trace["match_kind"] == "ambiguous":
                    add_pending(
                        "legacy_ambiguous_edition",
                        f"事故库 legacy_rowid={trace['legacy_rowid']} 可对应多个版次",
                        {"legacy_values": trace["legacy_values"],
                         "candidates": trace["candidate_json"]},
                        confidence="low",
                        note="多个版次提供同等证据，需结合作业日志确认当时版次",
                        ref_key=f"legacy_rowid={trace['legacy_rowid']}",
                    )

        # --- 原子提交：所有台账与维度在同一事务内 --------------------------
        summary = _commit_plan(db, plan, inject_failure=inject_failure)
        summary["run_id"] = run_id
        summary["phase"] = phase
        summary["label"] = label or phase
        return summary
    finally:
        db.close()


def _decide_site_op(plan: dict, op: dict, run_id: str, ts: str) -> None:
    existing = op["existing"]
    if existing is None:
        op["action"] = "appended"
        op["dimension_sql"] = "insert"
        plan["appends"].append({
            "run_id": run_id, "target_table": "dim_site", "dim_key": op["dim_key"],
            "action": "appended", "detail": f"新维度 {op['code']} 站点 {op['site_id']}（{op['site_name']}）",
            "created_at": ts,
        })
        plan["decisions"].append({
            "run_id": run_id, "target_table": "dim_site", "dim_key": op["dim_key"],
            "decision": "appended_new",
            "evidence_json": json_dumps({"reason": "自然键首次出现", "natural_key": ["source_code", "source_site_id"]}),
            "prior_run_id": None, "created_at": ts,
        })
        return

    conflicts = []
    agreed = []
    for field in ("site_name", "region", "opened_at", "capacity"):
        incoming = op.get(field)
        old = existing.get(field)
        if incoming is None:
            continue
        if old is None or norm(old) == norm(incoming):
            agreed.append(field)
        else:
            conflicts.append({"field": field, "incoming": incoming, "existing": old})
    enrich_fields = {}
    if not conflicts and existing.get("tier") in (None, "") and op.get("tier") is not None:
        enrich_fields["tier"] = op["tier"]

    if conflicts:
        op["action"] = "conflict_pending"
        op["dimension_sql"] = "none"
        plan["appends"].append({
            "run_id": run_id, "target_table": "dim_site", "dim_key": op["dim_key"],
            "action": "conflict_pending",
            "detail": "属性冲突，保留上次对账值，不覆盖",
            "created_at": ts,
        })
        plan["decisions"].append({
            "run_id": run_id, "target_table": "dim_site", "dim_key": op["dim_key"],
            "decision": "conflict_pending",
            "evidence_json": json_dumps({"conflicts": conflicts, "agreed_fields": agreed}),
            "prior_run_id": existing["first_run_id"], "created_at": ts,
        })
        plan["pending"].append({
            "run_id": run_id, "ref_type": "dimension_attribute_conflict",
            "subject": f"维度 {op['dim_key']} 跨版属性不一致",
            "ref_key": op["dim_key"],
            "evidence_json": json_dumps({"conflicts": conflicts}),
            "status": "open", "confidence": "high",
            "note": "证据显示同一自然键属性冲突，禁止覆盖上次对账",
            "created_at": ts,
        })
        return

    op["enrich_fields"] = enrich_fields
    if enrich_fields:
        op["action"] = "enriched"
        op["dimension_sql"] = "update_enrich"
        action_label = "enriched"
        decision = "enriched_evidence"
        detail = f"核心属性一致（{', '.join(agreed)}），补入新字段 {list(enrich_fields)}"
    else:
        op["action"] = "reused"
        op["dimension_sql"] = "update_verified"
        action_label = "reused"
        decision = "reused_evidence"
        detail = f"自然键与核心属性证据一致（{', '.join(agreed)}），复用既有维度"
    plan["appends"].append({
        "run_id": run_id, "target_table": "dim_site", "dim_key": op["dim_key"],
        "action": action_label, "detail": detail, "created_at": ts,
    })
    plan["decisions"].append({
        "run_id": run_id, "target_table": "dim_site", "dim_key": op["dim_key"],
        "decision": decision,
        "evidence_json": json_dumps({"matched_natural_key": op["dim_key"], "agreed_fields": agreed,
                                     "enriched_fields": enrich_fields}),
        "prior_run_id": existing["first_run_id"], "created_at": ts,
    })


def _decide_partition_op(plan: dict, op: dict, run_id: str, ts: str) -> None:
    existing = op["existing"]
    if existing is None:
        op["action"] = "appended"
        op["dimension_sql"] = "insert"
        plan["appends"].append({
            "run_id": run_id, "target_table": "dim_partition", "dim_key": op["dim_key"],
            "action": "appended",
            "detail": f"新分区维度 {op['dim_key']}（{op['partition_name']}，容量 {op['capacity']}）",
            "created_at": ts,
        })
        plan["decisions"].append({
            "run_id": run_id, "target_table": "dim_partition", "dim_key": op["dim_key"],
            "decision": "appended_new",
            "evidence_json": json_dumps({
                "reason": "换版带来的新粒度事实",
                "natural_key": ["source_code", "parent_site_id", "partition_code"],
                "source_partition_id": op["partition_id"],
            }),
            "prior_run_id": None, "created_at": ts,
        })
    else:
        op["action"] = "reused"
        op["dimension_sql"] = "update_verified"
        plan["appends"].append({
            "run_id": run_id, "target_table": "dim_partition", "dim_key": op["dim_key"],
            "action": "reused", "detail": "分区维度已存在，证据一致后复用", "created_at": ts,
        })
        plan["decisions"].append({
            "run_id": run_id, "target_table": "dim_partition", "dim_key": op["dim_key"],
            "decision": "reused_evidence",
            "evidence_json": json_dumps({"matched_natural_key": op["dim_key"]}),
            "prior_run_id": existing["first_run_id"], "created_at": ts,
        })


def _evaluate_rollup(plan: dict, parent_key: str, agg: dict, run_id: str, ts: str, add_pending) -> None:
    parent = agg["parent_existing"]
    evidence = {
        "parent_dim_key": parent_key,
        "partition_count": len(agg["components"]),
        "partition_capacity_sum": agg["sum_capacity"],
        "partition_zones": sorted(agg["zones"]),
        "partition_names": agg["names"],
        "parent_capacity": (parent or {}).get("capacity") if parent else None,
        "parent_region": (parent or {}).get("region") if parent else None,
        "parent_site_name": (parent or {}).get("site_name") if parent else None,
        "components": agg["components"],
    }
    if not parent:
        add_pending(
            "split_parent_check",
            f"拆分分区的父站点维度 {parent_key} 不存在，无法证据合并",
            evidence, confidence="low",
            note="先有父站点对账（换版前）才能认同拆分归并；本次只追加分区",
            ref_key=parent_key,
        )
        plan["decisions"].append({
            "run_id": run_id, "target_table": "dim_site", "dim_key": parent_key,
            "decision": "parent_missing_pending",
            "evidence_json": json_dumps(evidence), "prior_run_id": None, "created_at": ts,
        })
        plan["appends"].append({
            "run_id": run_id, "target_table": "dim_site", "dim_key": parent_key,
            "action": "pending_parent_reference", "detail": "父引用缺失，挂待核对", "created_at": ts,
        })
        return

    capacity_ok = int(parent["capacity"] or 0) == agg["sum_capacity"]
    zone_ok = (not agg["zones"]) or (parent["region"] in agg["zones"])
    name_ok = all(
        name and parent["site_name"] and str(name).startswith(str(parent["site_name"]))
        for name in agg["names"]
    )
    evidence["checks"] = {
        "capacity_conservation": capacity_ok,
        "zone_agreement": zone_ok,
        "name_prefix_agreement": name_ok,
    }
    sufficient = capacity_ok and zone_ok and name_ok
    if sufficient:
        plan["rollup_ops"].append({
            "dim_key": parent_key, "sum_capacity": agg["sum_capacity"],
            "note": (f"拆分 {len(agg['components'])} 分区容量合计 {agg['sum_capacity']} "
                     f"= 旧站容量 {parent['capacity']}；区域与名称前缀一致，证据充分，复用父维度"),
        })
        plan["appends"].append({
            "run_id": run_id, "target_table": "dim_site", "dim_key": parent_key,
            "action": "rollup_confirmed",
            "detail": "分区 rollup 证据认同既有父站点维度（不新增、不覆盖）",
            "created_at": ts,
        })
        plan["decisions"].append({
            "run_id": run_id, "target_table": "dim_site", "dim_key": parent_key,
            "decision": "parent_rollup_confirmed",
            "evidence_json": json_dumps(evidence),
            "prior_run_id": parent["first_run_id"], "created_at": ts,
        })
    else:
        add_pending(
            "split_rollup_mismatch",
            f"父站点 {parent_key} 的拆分 rollup 证据不足，暂缓合并",
            evidence, confidence="high",
            note="容量守恒/区域/名称前缀至少一项不成立，不覆盖上次对账",
            ref_key=parent_key,
        )
        plan["decisions"].append({
            "run_id": run_id, "target_table": "dim_site", "dim_key": parent_key,
            "decision": "rollup_mismatch_pending",
            "evidence_json": json_dumps(evidence),
            "prior_run_id": parent["first_run_id"], "created_at": ts,
        })


def _trace_legacy_row(lr: dict, candidate_obs: list[dict], run_id: str) -> dict:
    lvals = [norm(lr[f"v{i}"]) for i in range(6)]
    last_nonnull = max((i for i, v in enumerate(lvals) if v is not None), default=-1)
    core = lvals[: last_nonnull + 1]
    candidates = []
    for obs in candidate_obs:
        for row in obs["rows"]:
            seq = [norm(row[c["name"]]) for c in obs["columns"]]
            score = 0
            kind = None
            if core == seq:
                score, kind = 100, "exact_tuple"
            elif Counter(core) == Counter(seq):
                score, kind = 60, "value_set_reorder"
            elif len(core) > len(seq) and core[: len(seq)] == seq:
                score, kind = 30, "prefix_candidate"
            if score:
                candidates.append({
                    "score": score, "kind": kind,
                    "source_code": obs["code"], "edition_id": obs["edition_id"],
                    "source_rowid": int(row["_src_rowid"]),
                    "column_order": obs["column_order"],
                    "candidate_values": seq,
                })
    candidates.sort(key=lambda c: (-c["score"], c["source_code"], c["edition_id"], c["source_rowid"]))
    top_score = candidates[0]["score"] if candidates else None
    top = [c for c in candidates if c["score"] == top_score] if candidates else []
    if not candidates:
        kind, matched_code, matched_edition, matched_rowid = "none", None, None, None
    elif len(top) > 1 and top[0]["kind"] != "exact_tuple":
        kind, matched_code, matched_edition, matched_rowid = (
            "ambiguous", None, None, None)
    else:
        best = top[0]
        kind = best["kind"]
        matched_code, matched_edition, matched_rowid = (
            best["source_code"], best["edition_id"], best["source_rowid"])
    return {
        "legacy_rowid": int(lr["legacy_rowid"]),
        "job_tag": lr.get("job_tag"),
        "legacy_values": lvals,
        "match_kind": kind,
        "matched_source_code": matched_code,
        "matched_edition_id": matched_edition,
        "matched_source_rowid": matched_rowid,
        "candidate_json": candidates[:8],
        "trace_run_id": run_id,
    }


def _commit_plan(db: Database, plan: dict, inject_failure: bool) -> dict:
    run = plan["run"]
    with db.atomic():
        db.execute(
            "INSERT INTO run (run_id, phase, label, started_at, finished_at, status) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (run["run_id"], run["phase"], run["label"], run["started_at"],
             run["finished_at"], run["status"]),
        )
        for v in plan["versions"]:
            db.execute(
                "INSERT INTO source_version (run_id, source_code, source_label, edition_id, "
                "issued_at, schema_variant, grain, pk_column, source_path, file_sha256, "
                "payload_sha256, column_signature, column_order_json, row_count, observed_at) "
                "VALUES (:run_id,:source_code,:source_label,:edition_id,:issued_at,"
                ":schema_variant,:grain,:pk_column,:source_path,:file_sha256,:payload_sha256,"
                ":column_signature,:column_order_json,:row_count,:observed_at)",
                v,
            )
        for m in plan["mappings"]:
            db.execute(
                "INSERT INTO column_mapping (run_id, source_code, source_ordinal, source_column, "
                "source_type, canonical_field, match_method, mapping_note) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (m["run_id"], m["source_code"], m["source_ordinal"], m["source_column"],
                 m["source_type"], m["canonical_field"], m["match_method"], m["mapping_note"]),
            )

        ts = now_iso()
        for op in plan["site_ops"]:
            if op["dimension_sql"] == "insert":
                db.execute(
                    "INSERT INTO dim_site (dim_key, source_code, source_site_id, site_name, region, "
                    "opened_at, tier, capacity, grain, first_run_id, last_verified_run_id, "
                    "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?, 'site', ?,?,?,?)",
                    (op["dim_key"], op["code"], op["site_id"], op["site_name"], op["region"],
                     op["opened_at"], op["tier"], op["capacity"], run["run_id"], run["run_id"], ts, ts),
                )
            elif op["dimension_sql"] == "update_enrich":
                sets = ["last_verified_run_id=?", "updated_at=?"]
                params = [run["run_id"], ts]
                for field, col in (("tier", "tier"),):
                    if field in op.get("enrich_fields", {}):
                        sets.append(f"{col}=?")
                        params.append(op["enrich_fields"][field])
                params.append(op["dim_key"])
                db.execute(f"UPDATE dim_site SET {', '.join(sets)} WHERE dim_key=?", params)
            elif op["dimension_sql"] == "update_verified":
                db.execute(
                    "UPDATE dim_site SET last_verified_run_id=?, updated_at=? WHERE dim_key=?",
                    (run["run_id"], ts, op["dim_key"]),
                )

        for op in plan["partition_ops"]:
            if op["dimension_sql"] == "insert":
                db.execute(
                    "INSERT INTO dim_partition (dim_key, source_code, source_partition_id, "
                    "parent_site_key, parent_site_id, partition_code, partition_name, zone_code, "
                    "capacity, first_run_id, last_verified_run_id, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (op["dim_key"], op["code"], op["partition_id"], op["parent_site_key"],
                     op["parent_site_id"], op["partition_code"], op["partition_name"],
                     op["zone_code"], op["capacity"], run["run_id"], run["run_id"], ts, ts),
                )
            else:
                db.execute(
                    "UPDATE dim_partition SET last_verified_run_id=?, updated_at=? WHERE dim_key=?",
                    (run["run_id"], ts, op["dim_key"]),
                )

        for rollup in plan["rollup_ops"]:
            db.execute(
                "UPDATE dim_site SET partition_capacity_sum=?, evidence_note=?, "
                "last_verified_run_id=?, updated_at=? WHERE dim_key=?",
                (rollup["sum_capacity"], rollup["note"], run["run_id"], ts, rollup["dim_key"]),
            )

        for d in plan["decisions"]:
            db.execute(
                "INSERT INTO dimension_decision (run_id, target_table, dim_key, decision, "
                "evidence_json, prior_run_id, created_at) VALUES (?,?,?,?,?,?,?)",
                (d["run_id"], d["target_table"], d["dim_key"], d["decision"],
                 d["evidence_json"], d["prior_run_id"], d["created_at"]),
            )
        for lin in plan["lineage"]:
            db.execute(
                "INSERT INTO lineage (run_id, dim_table, dim_key, source_code, edition_id, "
                "source_path, source_table, source_rowid, source_pk_json, source_values_json, "
                "role, payload_hash, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (lin["run_id"], lin["dim_table"], lin["dim_key"], lin["source_code"],
                 lin["edition_id"], lin["source_path"], lin["source_table"], lin["source_rowid"],
                 lin["source_pk_json"], lin["source_values_json"], lin["role"],
                 lin["payload_hash"], lin["created_at"]),
            )
        for a in plan["appends"]:
            db.execute(
                "INSERT INTO run_append (run_id, target_table, dim_key, action, detail, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (a["run_id"], a["target_table"], a["dim_key"], a["action"], a["detail"], a["created_at"]),
            )
        for p in plan["pending"]:
            db.execute(
                "INSERT INTO pending_ref (run_id, ref_type, subject, ref_key, evidence_json, "
                "status, confidence, note, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (p["run_id"], p["ref_type"], p["subject"], p["ref_key"], p["evidence_json"],
                 p["status"], p["confidence"], p["note"], p["created_at"]),
            )
        for t in plan["legacy_traces"]:
            db.execute(
                "INSERT INTO legacy_trace (legacy_rowid, job_tag, legacy_values_json, match_kind, "
                "matched_source_code, matched_edition_id, matched_source_rowid, candidate_json, "
                "trace_run_id) VALUES (?,?,?,?,?,?,?,?,?)",
                (t["legacy_rowid"], t["job_tag"], json_dumps(t["legacy_values"]), t["match_kind"],
                 t["matched_source_code"], t["matched_edition_id"], t["matched_source_rowid"],
                 json_dumps(t["candidate_json"]), t["trace_run_id"]),
            )

        # 对账版本指针：只有整笔事务成功才会推进；失败时随事务一起回滚。
        dim_site_rows = list(db.query(
            "SELECT dim_key, source_code, source_site_id, site_name, region, opened_at, "
            "tier, capacity, partition_capacity_sum FROM dim_site ORDER BY dim_key"))
        dim_part_rows = list(db.query(
            "SELECT dim_key, source_code, source_partition_id, parent_site_key, "
            "partition_code, capacity FROM dim_partition ORDER BY dim_key"))
        checksum = sha256_bytes(json_dumps({
            "dim_site": dim_site_rows, "dim_partition": dim_part_rows,
        }).encode("utf-8"))
        counts = {
            "dim_site": len(dim_site_rows),
            "dim_partition": len(dim_part_rows),
            "open_pending": next(db.query("SELECT COUNT(*) AS c FROM pending_ref WHERE status='open'"))["c"],
            "lineage": next(db.query("SELECT COUNT(*) AS c FROM lineage"))["c"],
        }
        recon_id = f"RECON-{run['run_id']}"
        db.execute(
            "INSERT INTO reconciliation_version (recon_id, run_id, phase, created_at, status, "
            "dim_site_count, dim_partition_count, open_pending_count, lineage_count, checksum) "
            "VALUES (?,?,?,?, 'committed', ?,?,?,?,?)",
            (recon_id, run["run_id"], run["phase"], ts,
             counts["dim_site"], counts["dim_partition"], counts["open_pending"],
             counts["lineage"], checksum),
        )
        db.execute(
            "INSERT INTO current_reconciliation (id, recon_id, updated_at) VALUES (1, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET recon_id=excluded.recon_id, updated_at=excluded.updated_at",
            (recon_id, ts),
        )
        db.execute(
            "INSERT INTO task_meta (key, value) VALUES ('final_run_id', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (run["run_id"],),
        )

        if inject_failure:
            raise RuntimeError("INJECTED_FAILURE：模拟导入中途失败，整笔对账必须回滚")

    appended = sum(1 for a in plan["appends"] if a["action"] == "appended")
    return {
        "run_id": run["run_id"],
        "versions": [v["edition_id"] for v in plan["versions"]],
        "site_ops": len(plan["site_ops"]),
        "partition_ops": len(plan["partition_ops"]),
        "appended_dim_rows": appended,
        "pending_created": len(plan["pending"]),
        "legacy_traces": Counter(t["match_kind"] for t in plan["legacy_traces"]),
        "counts": counts,
        "checksum": checksum,
    }


# ---------------------------------------------------------------------------
# 4) 编排：build -> before -> after(同时重放) -> 快照/导出/报告
# ---------------------------------------------------------------------------


def reset_warehouse(paths: dict) -> None:
    for key in ("warehouse",):
        p = paths[key]
        for suffix in ("", "-wal", "-shm"):
            target = Path(str(p) + suffix)
            if target.exists():
                target.unlink()


def export_phase_exports(paths: dict, before_run_id: str, after_run_id: str) -> None:
    exp = paths["exports"]
    queries = {
        "source_version": "SELECT * FROM source_version ORDER BY run_id, source_code",
        "column_mapping": "SELECT * FROM column_mapping ORDER BY run_id, source_code, source_ordinal",
        "dim_site": "SELECT * FROM dim_site ORDER BY dim_key",
        "dim_partition": "SELECT * FROM dim_partition ORDER BY dim_key",
        "run_append": "SELECT * FROM run_append ORDER BY append_id",
        "pending_ref": "SELECT * FROM pending_ref ORDER BY ref_id",
        "legacy_trace": "SELECT * FROM legacy_trace ORDER BY legacy_rowid",
        "lineage": "SELECT * FROM lineage ORDER BY lineage_id",
        "reconciliation_version": "SELECT * FROM reconciliation_version ORDER BY created_at",
    }
    for name, sql in queries.items():
        export_csv(paths["warehouse"], sql, exp / f"{name}.csv")
    phase_sql = {
        "before_swap": before_run_id,
        "after_swap": after_run_id,
    }
    for phase, run_id in phase_sql.items():
        folder = exp / phase
        for table in ("source_version", "column_mapping", "run_append", "pending_ref", "lineage"):
            export_csv(
                paths["warehouse"],
                f"SELECT * FROM {table} WHERE run_id=? ORDER BY 1",
                folder / f"{table}.csv",
                (run_id,),
            )
        if phase == "before_swap":
            export_csv(paths["warehouse"],
                       "SELECT ds.* FROM dim_site ds WHERE ds.first_run_id=?",
                       folder / "dim_site_first_seen.csv", (run_id,))
        else:
            export_csv(paths["warehouse"],
                       "SELECT dp.* FROM dim_partition dp WHERE dp.first_run_id=?",
                       folder / "dim_partition_first_seen.csv", (run_id,))


def collect_report(paths: dict, before_summary: dict, after_summary: dict) -> dict:
    conn = sqlite3.connect(str(paths["warehouse"]))
    conn.row_factory = sqlite3.Row
    try:
        def all_rows(sql, params=()):
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

        runs = all_rows("SELECT * FROM run ORDER BY started_at")
        versions = all_rows("SELECT * FROM source_version ORDER BY run_id, source_code")
        mappings = all_rows("SELECT * FROM column_mapping ORDER BY run_id, source_code, source_ordinal")
        appends = all_rows("SELECT * FROM run_append ORDER BY append_id")
        pending = all_rows("SELECT * FROM pending_ref ORDER BY ref_id")
        traces = all_rows("SELECT * FROM legacy_trace ORDER BY legacy_rowid")
        lineage = all_rows("SELECT * FROM lineage ORDER BY lineage_id")
        dim_site = all_rows("SELECT * FROM dim_site ORDER BY dim_key")
        dim_part = all_rows("SELECT * FROM dim_partition ORDER BY dim_key")
        decisions = all_rows("SELECT * FROM dimension_decision ORDER BY decision_id")
        recon = all_rows("SELECT * FROM reconciliation_version ORDER BY created_at")
        current = all_rows("SELECT * FROM current_reconciliation WHERE id=1")
        final_run = next((r["value"] for r in all_rows(
            "SELECT value FROM task_meta WHERE key='final_run_id'")), after_summary["run_id"])
    finally:
        conn.close()

    # 证据完整性检查
    checks = []

    def check(name: str, ok: bool, detail: str):
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    final_versions = [v for v in versions if v["run_id"] == final_run]
    check("最终同时重放恰好使用两份实际版本",
          len(final_versions) == 2 and {v["source_code"] for v in final_versions} == {"A", "B"},
          "；".join(f"{v['source_code']}={v['edition_id']}({v['grain']})" for v in final_versions))
    a2 = next((v for v in final_versions if v["source_code"] == "A"), None)
    check("来源 A 实际版次为列重排的 A-2.0",
          bool(a2) and a2["edition_id"] == "A-2.0" and a2["column_order_json"].index('"region"') < a2["column_order_json"].index('"site_id"'),
          a2["column_order_json"] if a2 else "缺失")
    b2 = next((v for v in final_versions if v["source_code"] == "B"), None)
    check("来源 B 实际版次为拆分粒度的 B-2.0",
          bool(b2) and b2["edition_id"] == "B-2.0" and b2["grain"] == "site_partition" and b2["row_count"] == 3,
          f"grain={b2['grain'] if b2 else None}, rows={b2['row_count'] if b2 else None}")
    check("两份来件文件哈希与登记一致",
          all(v["file_sha256"] == sha256_file(Path(v["source_path"])) for v in final_versions),
          "file_sha256 全部可复算")
    unmapped = [m for m in mappings if m["canonical_field"] is None]
    check("所有来源列都按名字完成映射（无位置猜义）", not unmapped,
          f"未映射列 {len(unmapped)} 个")
    appended_final = [a for a in appends if a["run_id"] == final_run and a["action"] == "appended"]
    check("最终重放真正追加 1 个站点维度(A:4) + 3 个分区维度",
          len(appended_final) == 4 and {a["dim_key"] for a in appended_final} ==
          {"A:4", "B:1:P1", "B:1:P2", "B:2:MAIN"},
          "；".join(a["dim_key"] for a in appended_final))
    reused_site = [
        a for a in appends
        if a["run_id"] == final_run and a["target_table"] == "dim_site"
        and a["dim_key"] in {"A:1", "A:2", "A:3", "B:1", "B:2"}
        and a["action"] in ("reused", "enriched", "rollup_confirmed")
    ]
    check("既有 5 个站点维度仅在证据一致时复用（A1-3 补字段 / B1-2 拆分 rollup 确认）",
          len(reused_site) == 5,
          "；".join(f'{a["dim_key"]}:{a["action"]}' for a in reused_site))
    check("每个维度行都有至少一条指向真实 rowid 的血缘",
          _lineage_covers_dims(lineage, dim_site, dim_part),
          f"lineage {len(lineage)} 条 / dim_site {len(dim_site)} / dim_partition {len(dim_part)}")
    open_pending = [p for p in pending if p["status"] == "open"]
    check("存在可查询的待核对引用（跨源编号重叠 + 事故库对不回行）",
          any(p["ref_type"] == "cross_source_id_overlap" for p in open_pending)
          and any(p["ref_type"] == "legacy_unresolved" for p in open_pending),
          f"open pending {len(open_pending)} 条：" + "、".join(sorted({p["ref_type"] for p in open_pending})))
    trace_kinds = Counter(t["match_kind"] for t in traces)
    check("事故库 12 行逐行取证完成且包含 none/reorder/exact",
          len(traces) == 12 and trace_kinds.get("none", 0) >= 1
          and trace_kinds.get("value_set_reorder", 0) >= 2
          and trace_kinds.get("exact_tuple", 0) >= 1,
          dict(trace_kinds))
    check("当前对账指针指向最后一次成功重放",
          bool(current) and current[0]["recon_id"] == f"RECON-{final_run}",
          current[0]["recon_id"] if current else "无指针")

    return {
        "task_id": TASK_ID,
        "schema_version": SCHEMA_VERSION,
        "generated_at": now_iso(),
        "final_run_id": final_run,
        "before_summary": before_summary,
        "after_summary": after_summary,
        "runs": runs,
        "source_versions": versions,
        "column_mappings": mappings,
        "dim_site": dim_site,
        "dim_partition": dim_part,
        "run_appends": appends,
        "pending_refs": pending,
        "legacy_traces": traces,
        "dimension_decisions": decisions,
        "lineage": lineage,
        "reconciliation_versions": recon,
        "current_reconciliation": current,
        "checks": checks,
        "all_checks_passed": all(c["ok"] for c in checks),
    }


def _lineage_covers_dims(lineage, dim_site, dim_part) -> bool:
    covered = {(l["dim_table"], l["dim_key"]) for l in lineage}
    for d in dim_site:
        if ("dim_site", d["dim_key"]) not in covered:
            return False
    for d in dim_part:
        if ("dim_partition", d["dim_key"]) not in covered:
            return False
    return True


def render_report_markdown(report: dict) -> str:
    lines = [
        f"# {TASK_ID} 换版重放对账报告",
        "",
        f"生成时间（UTC）：{report['generated_at']}  ",
        f"最终同时重放 run：`{report['final_run_id']}`  ",
        f"硬性证据检查：**{'全部通过' if report['all_checks_passed'] else '存在失败'}**",
        "",
        "## 1. 实际使用的两份版本（sqlite-utils 附库核实）",
        "",
        md_table([{
            "run": v["run_id"].split("-")[1] if "-" in v["run_id"] else v["run_id"],
            "来源": v["source_code"],
            "版次": v["edition_id"],
            "粒度": v["grain"],
            "行数": v["row_count"],
            "文件": Path(v["source_path"]).name,
            "file_sha256(前12)": v["file_sha256"][:12],
            "列顺序": v["column_order_json"],
        } for v in report["source_versions"]]),
        "## 2. 列映射（按列名/别名，附 PRAGMA table_info 实际序位）",
        "",
        md_table([{
            "run": m["run_id"], "来源": m["source_code"],
            "原序位(1-based)": m["source_ordinal"] + 1,
            "原列名": m["source_column"], "类型": m["source_type"],
            "规范字段": m["canonical_field"] or "—",
            "映射方式": m["match_method"], "序位变化证据": m["mapping_note"] or "—",
        } for m in report["column_mappings"]], limit=40),
        "## 3. 每次真正追加的维度",
        "",
        md_table([{
            "run": a["run_id"], "目标表": a["target_table"], "维度键": a["dim_key"],
            "动作": a["action"], "说明": a["detail"],
        } for a in report["run_appends"]]),
        "## 4. 规范维度现状",
        "",
        "### dim_site（站点粒度，自然键 source_code:source_site_id）",
        "",
        md_table([{k: d[k] for k in ("dim_key", "source_code", "source_site_id", "site_name",
                                    "region", "opened_at", "tier", "capacity",
                                    "partition_capacity_sum", "first_run_id", "last_verified_run_id")}
                 for d in report["dim_site"]]),
        "### dim_partition（B-2.0 拆分分区粒度）",
        "",
        md_table([{k: d[k] for k in ("dim_key", "source_partition_id", "parent_site_key",
                                    "partition_code", "partition_name", "zone_code", "capacity")}
                 for d in report["dim_partition"]]),
        "## 5. 待核对引用（pending_ref）",
        "",
        md_table([{
            "ref_id": p["ref_id"], "run": p["run_id"], "类型": p["ref_type"],
            "对象": p["subject"], "状态": p["status"], "置信": p["confidence"],
            "说明": p["note"],
        } for p in report["pending_refs"]]),
        "## 6. 事故同名库逐行取证（legacy_trace）",
        "",
        md_table([{
            "legacy_rowid": t["legacy_rowid"], "作业标签": t["job_tag"],
            "判定": t["match_kind"], "追到来源": f"{t['matched_source_code'] or '?'} / "
            f"{t['matched_edition_id'] or '?'} / rowid {t['matched_source_rowid'] if t['matched_source_rowid'] is not None else '—'}",
            "原始值": t["legacy_values_json"],
        } for t in report["legacy_traces"]]),
        "## 7. 血缘：维度 -> 真实原行",
        "",
        md_table([{
            "维度表": l["dim_table"], "维度键": l["dim_key"], "run": l["run_id"],
            "来源": l["source_code"], "版次": l["edition_id"], "真实 rowid": l["source_rowid"],
            "角色": l["role"], "原行值": l["source_values_json"],
        } for l in report["lineage"]], limit=60),
        "## 8. 对账版本指针（部分失败不覆盖上次对账）",
        "",
        md_table([{
            "recon_id": r["recon_id"], "run": r["run_id"], "phase": r["phase"],
            "状态": r["status"], "dim_site": r["dim_site_count"],
            "dim_partition": r["dim_partition_count"], "open_pending": r["open_pending_count"],
            "lineage": r["lineage_count"], "checksum(前12)": r["checksum"][:12],
        } for r in report["reconciliation_versions"]]),
        "",
        "当前指针：`" + (report["current_reconciliation"][0]["recon_id"]
                       if report["current_reconciliation"] else "无") + "`",
        "",
        "## 9. 证据检查",
        "",
        md_table([{"检查项": c["name"], "结果": "PASS" if c["ok"] else "FAIL", "证据": c["detail"]}
                  for c in report["checks"]]),
        "",
    ]
    return "\n".join(lines)


def replay_all(root: Path | str, reset: bool = True) -> dict:
    paths = deliverable_paths(root)
    if reset:
        reset_warehouse(paths)
    init_warehouse(paths["warehouse"]).close()
    before = run_phase(
        paths["warehouse"], phase="before_swap",
        primaries=[("A", paths["hist_a"]), ("B", paths["hist_b"])],
        label="换版前重放：A-1.0 原始列序 + B-1.0 旧站粒度（两份历史来件）",
    )
    backup_database(paths["warehouse"], paths["snap_before"])
    after = run_phase(
        paths["warehouse"], phase="simultaneous_replay",
        primaries=[("A", paths["inbox_a"]), ("B", paths["inbox_b"])],
        forensic=[("hist_a", paths["hist_a"]), ("hist_b", paths["hist_b"]),
                  ("legacy", paths["incident"])],
        label="换版后同时重放：A-2.0 列重排 + B-2.0 拆分分区（同一次运行附库核实两份实际版本）",
    )
    backup_database(paths["warehouse"], paths["snap_after"])
    export_phase_exports(paths, before["run_id"], after["run_id"])
    report = collect_report(paths, before, after)
    write_json(paths["reports"] / "replay_report.json", report)
    (paths["reports"] / "replay_report.md").write_text(
        render_report_markdown(report), encoding="utf-8")
    return {"paths": paths, "before": before, "after": after, "report": report}


# ---------------------------------------------------------------------------
# 5) verify / selfcheck
# ---------------------------------------------------------------------------


def run_verification(root: Path | str) -> tuple[bool, str]:
    paths = deliverable_paths(root)
    report = collect_report(paths, {"run_id": "n/a"}, {"run_id": "n/a"})
    db = Database(paths["warehouse"])
    live_sections = []
    try:
        # 用 sqlite-utils 附库对交付的两份当前来件做实时核实（只读语义上的 SELECT）。
        db.attach("verify_a", paths["inbox_a"])
        db.attach("verify_b", paths["inbox_b"])
        for alias, code in (("verify_a", "A"), ("verify_b", "B")):
            cols = db.execute(f"PRAGMA {alias}.table_info(sites)").fetchall()
            live_sections.append(f"### 附库 `{alias}` -> {paths[f'inbox_{code.lower()}'].name}\n")
            live_sections.append(md_table([
                {"cid(0-based)": c[0], "列名": c[1], "类型": c[2], "PK": c[5]} for c in cols]))
            rows = list(db.query(f"SELECT rowid AS src_rowid, * FROM {alias}.sites ORDER BY rowid"))
            live_sections.append(md_table(rows, limit=10))
        # 头条查询：库里可直接查到的四类事实
        headline_queries = [
            ("实际使用的两份版本",
             "SELECT source_code, edition_id, grain, row_count, column_order_json "
             "FROM v_run_versions WHERE run_id = (SELECT value FROM task_meta WHERE key='final_run_id')"),
            ("每次真正追加的维度",
             "SELECT run_id, target_table, dim_key, action FROM run_append "
             "WHERE action='appended' ORDER BY append_id"),
            ("待核对引用（未关闭）",
             "SELECT ref_type, subject, confidence FROM v_pending_open ORDER BY ref_id"),
            ("维度到真实原行的血缘",
             "SELECT dim_table, dim_key, run_id, source_code, edition_id, source_rowid, role "
             "FROM lineage ORDER BY lineage_id LIMIT 30"),
        ]
        query_sections = []
        for title, sql in headline_queries:
            rows = list(db.query(sql))
            query_sections.append(f"### {title}\n\nSQL:\n\n```sql\n{sql}\n```\n\n" + md_table(rows, limit=40))
    finally:
        db.close()

    md = [
        f"# {TASK_ID} 交付核实报告（verify）", "",
        f"生成时间（UTC）：{now_iso()}", "",
        "## 附库实时核实（sqlite-utils `Database.attach` + `PRAGMA table_info`）", "",
        *live_sections,
        "## 库内头条证据查询", "",
        *query_sections,
        "## 自动断言", "",
        md_table([{"检查项": c["name"], "结果": "PASS" if c["ok"] else "FAIL", "证据": c["detail"]}
                  for c in report["checks"]]),
        "",
        f"**结论：{'全部断言通过' if report['all_checks_passed'] else '存在断言失败'}**", "",
    ]
    paths["reports"].mkdir(parents=True, exist_ok=True)
    (paths["reports"] / "verification.md").write_text("\n".join(md), encoding="utf-8")

    # 控制台摘要
    print(f"[verify] 报告写入 {paths['reports'] / 'verification.md'}")
    for c in report["checks"]:
        print(f"  [{'PASS' if c['ok'] else 'FAIL'}] {c['name']} -- {c['detail']}")
    print(f"[verify] all_checks_passed={report['all_checks_passed']}")
    return report["all_checks_passed"], "\n".join(md)


def run_selfcheck(root: Path | str | None = None) -> dict:
    """在临时目录里验证：失败回滚不覆盖对账、幂等重放零新增、换版可被附库识别。"""
    tmp_ctx = None
    if root is None:
        tmp_ctx = tempfile.TemporaryDirectory(prefix="sites-reconcile-selfcheck-")
        root = Path(tmp_ctx.name)
    root = Path(root)
    result = {"failure_isolation": None, "idempotent_rerun": None, "race_detection": None}
    try:
        build_deliverables(root)
        replay_all(root, reset=True)
        paths = deliverable_paths(root)

        def snapshot_state():
            conn = sqlite3.connect(str(paths["warehouse"]))
            try:
                pointer = conn.execute("SELECT recon_id FROM current_reconciliation WHERE id=1").fetchone()[0]
                counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                          for t in ("run", "source_version", "dim_site", "dim_partition",
                                    "run_append", "pending_ref", "lineage", "reconciliation_version")}
                checksum = conn.execute(
                    "SELECT checksum FROM reconciliation_version WHERE recon_id=(SELECT recon_id FROM current_reconciliation)"
                ).fetchone()[0]
            finally:
                conn.close()
            return pointer, counts, checksum

        pointer_before, counts_before, checksum_before = snapshot_state()

        # 1) 注入失败：新 run 的全部写入必须回滚，指针/计数/校验和不变。
        failure_raised = False
        try:
            run_phase(
                paths["warehouse"], phase="simultaneous_replay",
                primaries=[("A", paths["inbox_a"]), ("B", paths["inbox_b"])],
                forensic=[("hist_a", paths["hist_a"]), ("hist_b", paths["hist_b"]),
                          ("legacy", paths["incident"])],
                label="自检：注入失败的重放", inject_failure=True,
            )
        except RuntimeError as exc:
            failure_raised = "INJECTED_FAILURE" in str(exc)
        pointer_after, counts_after, checksum_after = snapshot_state()
        result["failure_isolation"] = {
            "injected_error_propagated": failure_raised,
            "pointer_unchanged": pointer_before == pointer_after,
            "counts_unchanged": counts_before == counts_after,
            "checksum_unchanged": checksum_before == checksum_after,
            "pointer_before": pointer_before, "pointer_after": pointer_after,
        }

        # 2) 幂等重放：同样两份当前来件再跑一次，不应追加任何维度行。
        rerun = run_phase(
            paths["warehouse"], phase="simultaneous_replay",
            primaries=[("A", paths["inbox_a"]), ("B", paths["inbox_b"])],
            forensic=[("hist_a", paths["hist_a"]), ("hist_b", paths["hist_b"]),
                      ("legacy", paths["incident"])],
            label="自检：幂等重放",
        )
        conn = sqlite3.connect(str(paths["warehouse"]))
        try:
            new_appended = conn.execute(
                "SELECT COUNT(*) FROM run_append WHERE run_id=? AND action='appended'",
                (rerun["run_id"],),
            ).fetchone()[0]
            dim_counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                          for t in ("dim_site", "dim_partition")}
        finally:
            conn.close()
        result["idempotent_rerun"] = {
            "new_run_id": rerun["run_id"],
            "appended_dim_rows_in_rerun": new_appended,
            "dim_counts": dim_counts,
            "idempotent": new_appended == 0,
        }

        # 3) 换版检测：同一收件路径先放 A-1.0，再原子替换为 A-2.0，附库核实必须识别差异。
        race_dir = root / "race-inbox"
        race_dir.mkdir(parents=True, exist_ok=True)
        race_path = race_dir / "sites.sqlite"
        build_source_db(race_path, EDITION_SPECS[0])  # A-1.0
        db = Database(paths["warehouse"])
        try:
            db.attach("race_a", race_path)
            obs_v1 = inspect_source(db, "race_a", race_path, "A")
            db.execute("DETACH DATABASE race_a")
        finally:
            db.close()
        swapped = race_dir / "sites.v2.sqlite"
        build_source_db(swapped, EDITION_SPECS[1])  # A-2.0
        os.replace(swapped, race_path)  # 同名库被换版复用
        db = Database(paths["warehouse"])
        try:
            db.attach("race_a2", race_path)
            obs_v2 = inspect_source(db, "race_a2", race_path, "A")
        finally:
            db.close()
        result["race_detection"] = {
            "same_path": str(race_path),
            "before_swap_edition": obs_v1["edition_id"],
            "after_swap_edition": obs_v2["edition_id"],
            "file_hash_changed": obs_v1["file_sha256"] != obs_v2["file_sha256"],
            "column_order_changed": obs_v1["column_order"] != obs_v2["column_order"],
            "detected": obs_v1["edition_id"] == "A-1.0" and obs_v2["edition_id"] == "A-2.0"
                        and obs_v1["file_sha256"] != obs_v2["file_sha256"],
        }
        fi, ir, rd = result["failure_isolation"], result["idempotent_rerun"], result["race_detection"]
        ok = (
            fi["injected_error_propagated"]
            and fi["pointer_unchanged"]
            and fi["counts_unchanged"]
            and fi["checksum_unchanged"]
            and ir["idempotent"]
            and rd["detected"]
        )
        result["selfcheck_passed"] = ok
        print("[selfcheck] 失败隔离:", result["failure_isolation"])
        print("[selfcheck] 幂等重放:", result["idempotent_rerun"])
        print("[selfcheck] 换版检测:", result["race_detection"])
        print(f"[selfcheck] passed={ok}")
        return result
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sites_reconcile.py",
        description="GSB1109-PERSONAL-62853 同名 sites 来件换版重放与对账",
    )
    parser.add_argument("--root", default=str(REPO_ROOT),
                        help="工作根目录（默认脚本所在仓库根）")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("build", help="生成两个轻量来件、换版前版本与事故现场库")
    p_replay = sub.add_parser("replay", help="执行换版前 + 换版后同时重放")
    p_replay.add_argument("--no-reset", action="store_true", help="保留现有仓库，追加新 run")
    sub.add_parser("verify", help="对交付仓库执行证据断言并写 verification.md")
    sub.add_parser("selfcheck", help="临时目录验证失败隔离/幂等/换版检测")
    sub.add_parser("all", help="build -> replay -> verify -> selfcheck")
    args = parser.parse_args(argv)
    root = Path(args.root)

    if args.command == "build":
        out = build_deliverables(root)
        for f in out["files"]:
            size = Path(f).stat().st_size
            print(f"[build] {Path(f).relative_to(root)} ({size} bytes)")
        return 0
    if args.command == "replay":
        result = replay_all(root, reset=not args.no_reset)
        r = result["report"]
        print(f"[replay] final_run={r['final_run_id']} "
              f"checks={'ALL PASS' if r['all_checks_passed'] else 'HAS FAIL'}")
        print(f"[replay] report: {result['paths']['reports'] / 'replay_report.md'}")
        return 0 if r["all_checks_passed"] else 1
    if args.command == "verify":
        ok, _ = run_verification(root)
        return 0 if ok else 1
    if args.command == "selfcheck":
        result = run_selfcheck(root)
        return 0 if result["selfcheck_passed"] else 1
    if args.command == "all":
        build_deliverables(root)
        result = replay_all(root, reset=True)
        if not result["report"]["all_checks_passed"]:
            run_verification(root)
            return 1
        ok, _ = run_verification(root)
        selfcheck = run_selfcheck(None)
        write_json(deliverable_paths(root)["reports"] / "selfcheck.json", selfcheck)
        print(f"[all] selfcheck 证据已写入 {deliverable_paths(root)['reports'] / 'selfcheck.json'}")
        return 0 if ok and selfcheck["selfcheck_passed"] else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
