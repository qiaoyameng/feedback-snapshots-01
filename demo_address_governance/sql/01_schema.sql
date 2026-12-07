-- 01_schema.sql
-- 目标库结构：旧宽表保留为原始事实层，维度与链路旁挂，全部外键可空以容纳后到证据。

PRAGMA foreign_keys = ON;

-- 1) 旧宽表（既有系统，结构一行不改；旧查询继续跑在这张表上）
CREATE TABLE shipment_addr_wide (
    fact_id     TEXT PRIMARY KEY,           -- 原事实 ID，全程不可变
    doc_no      TEXT NOT NULL,
    amount      INTEGER NOT NULL,           -- 用于合计复查
    addr_text   TEXT,                       -- 来源定位 + 自由填写混合文本
    addr_source TEXT NOT NULL,              -- SRC_A / FREEFORM
    geo_status  TEXT NOT NULL CHECK (geo_status IN ('confirmed', 'pending')),
    updated_at  TEXT NOT NULL
);

-- 2) 来源登记：新来源先登记再产生维度决定
CREATE TABLE source_registry (
    source_id    TEXT PRIMARY KEY,
    source_name  TEXT NOT NULL,
    trust_tier   TEXT NOT NULL,             -- register / survey
    received_at  TEXT NOT NULL
);

-- 3) 地址维表：验证键是代理键 addr_key，文本本身永远不是键
CREATE TABLE addr_dim (
    addr_key      TEXT PRIMARY KEY,         -- 代理验证键 A001/A002/...
    addr_text     TEXT NOT NULL,            -- 观测到的原文（允许跨域重复）
    domain_id     TEXT NOT NULL,            -- 地址域：登记辖区 / 外业调查域
    source_id     TEXT NOT NULL REFERENCES source_registry(source_id),
    norm_text     TEXT NOT NULL,
    addr_status   TEXT NOT NULL CHECK (addr_status IN ('verified', 'retired')),
    first_seen_run TEXT NOT NULL,
    verified_at   TEXT NOT NULL,
    UNIQUE (addr_text, domain_id, source_id) -- 同文本在不同域/来源下是不同实体
);

-- 4) 事实-维度链路表：宽表与维表之间的唯一外键载体，addr_key 可空
--    外键在下一步用 sqlite-utils transform 挂接
CREATE TABLE shipment_addr_link (
    fact_id                TEXT PRIMARY KEY,
    addr_key               TEXT,            -- 未证实前为 NULL，绝不预绑定
    link_status            TEXT NOT NULL
        CHECK (link_status IN ('verified', 'pending', 'unextractable')),
    addr_text_at_decision  TEXT,
    decided_run            TEXT NOT NULL,
    decided_at             TEXT NOT NULL
);

-- 5) 链路决定历史：后到证据改写决定时，旧决定追加留存
CREATE TABLE shipment_addr_link_history (
    fact_id               TEXT NOT NULL,
    addr_key              TEXT,
    link_status           TEXT NOT NULL,
    addr_text_at_decision TEXT,
    decided_run           TEXT NOT NULL,
    decided_at            TEXT NOT NULL,
    superseded_run        TEXT NOT NULL,
    superseded_at         TEXT NOT NULL
);

-- 6) 关系型历史快照：每轮治理保留一份宽表全量镜像
CREATE TABLE shipment_addr_wide_snap (
    snap_version TEXT NOT NULL,
    snap_at      TEXT NOT NULL,
    fact_id      TEXT NOT NULL,
    doc_no       TEXT NOT NULL,
    amount       INTEGER NOT NULL,
    addr_text    TEXT,
    addr_source  TEXT NOT NULL,
    geo_status   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (snap_version, fact_id)
);
