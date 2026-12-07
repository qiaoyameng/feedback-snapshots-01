"""站点事实库的存储层：基于本机 sqlite-utils 建库与建表。

表结构围绕三条主线：

* ``dim_segment`` 维度生效段：站点 + 半开时段 ``[valid_from, valid_to)``，
  同一生效段的更正以更高的 ``rev`` 追加新证据行，从不改写旧行；
* ``fact`` 事实：事实 ID、站点、事件时刻，以及首次被冻结进的报表版次；
* ``report`` / ``report_attribution`` 报表与签发时冻结的归属快照；
* ``attribution`` 当前归属工作表：每次重算按 ``fact_id`` 幂等 upsert。
"""

from __future__ import annotations

from pathlib import Path
from typing import Union

from sqlite_utils import Database

# 业务时间统一使用 ``YYYY-MM-DDTHH:MM:SS`` 的 ISO 字符串，
# 定宽格式保证字符串字典序与时间先后一致，半开比较可直接下推到 SQL。
SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS dim_segment (
    dim_id       TEXT PRIMARY KEY,              -- 维度段（归属对象）稳定标识
    site         TEXT NOT NULL,                  -- 站点
    object_name  TEXT NOT NULL,                  -- 实际归属对象名称（旧名/更正后新名…）
    valid_from   TEXT NOT NULL,                  -- 生效起点，含
    valid_to     TEXT,                           -- 生效终点，不含；NULL 表示开放区间
    rev          INTEGER NOT NULL DEFAULT 1,     -- 证据版次：同段更正越大越新
    source       TEXT NOT NULL DEFAULT 'initial', -- 证据来源（初装/修订单/区间修订…）
    note         TEXT,
    received_at  TEXT NOT NULL                    -- 该维度证据入库的系统时刻
);
CREATE INDEX IF NOT EXISTS idx_dim_segment_site_time
    ON dim_segment(site, valid_from, valid_to);

CREATE TABLE IF NOT EXISTS fact (
    fact_id                TEXT PRIMARY KEY,     -- 事实 ID（如 e1、e2）
    site                   TEXT NOT NULL,
    event_time             TEXT NOT NULL,         -- 事件时刻
    detail                 TEXT,
    frozen_report_version  TEXT,                  -- 首次冻结该事实的报表版次（R1/R2…）
    created_at             TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fact_site_time ON fact(site, event_time);

CREATE TABLE IF NOT EXISTS report (
    report_version  TEXT PRIMARY KEY,            -- 报表版次：R1 首报、R2 夜间复核…
    kind            TEXT NOT NULL,               -- first / night_review / recompute
    issued_at       TEXT NOT NULL,
    title           TEXT
);

CREATE TABLE IF NOT EXISTS report_attribution (
    report_version  TEXT NOT NULL
        REFERENCES report(report_version),
    fact_id         TEXT NOT NULL
        REFERENCES fact(fact_id),
    dim_id          TEXT NOT NULL,               -- 签发时实际采用的维度段（永久指向）
    object_name     TEXT NOT NULL,               -- 签发时冻结的归属对象名
    adopted_at      TEXT NOT NULL,
    PRIMARY KEY (report_version, fact_id)
);

CREATE TABLE IF NOT EXISTS attribution (
    fact_id       TEXT PRIMARY KEY
        REFERENCES fact(fact_id),
    site          TEXT NOT NULL,
    event_time    TEXT NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('matched', 'pending')),
    dim_id        TEXT,                          -- 暂无符合时段的维度时为 NULL（待补）
    object_name   TEXT,
    rev           INTEGER,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_attribution_site ON attribution(site);
"""


def connect(path: Union[str, Path, None] = None) -> Database:
    """打开一个 sqlite-utils Database；``None`` 时使用内存库。"""
    if path is None:
        return Database(":memory:")
    return Database(str(path))


def init_schema(db: Database) -> None:
    """创建站点事实库所需的全部表与索引（幂等，可重复调用）。"""
    db.executescript(SCHEMA_SQL)
