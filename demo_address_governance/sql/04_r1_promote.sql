-- 04_r1_promote.sql
-- R1 第 2 段：把 sqlite-utils extract 产出的去重维度升格为受治理维表，
-- 并只对暂存内的事实改写链路决定。宽表仍然一行不改。

-- 1) 升格：代理验证键 A001...，文本去重结果来自 addr_dim_extract_r1
INSERT INTO addr_dim
(addr_key, addr_text, domain_id, source_id, norm_text, addr_status, first_seen_run, verified_at)
SELECT 'A' || printf('%03d', row_number() OVER (ORDER BY e.addr_text)),
       e.addr_text,
       'REG-DOMAIN-1',
       'SRC_REG',
       lower(replace(e.addr_text, ' ', '')),
       'verified',
       'R1-verified',
       '2026-12-01T09:00:00Z'
FROM addr_dim_extract_r1 e
WHERE NOT EXISTS (
    SELECT 1 FROM addr_dim d
    WHERE d.addr_text = e.addr_text
      AND d.domain_id = 'REG-DOMAIN-1'
      AND d.source_id = 'SRC_REG'
);

-- 2) 旧决定追加进历史表
INSERT INTO shipment_addr_link_history
(fact_id, addr_key, link_status, addr_text_at_decision, decided_run, decided_at,
 superseded_run, superseded_at)
SELECT l.fact_id, l.addr_key, l.link_status, l.addr_text_at_decision,
       l.decided_run, l.decided_at, 'R1-verified', '2026-12-01T09:00:00Z'
FROM shipment_addr_link l
JOIN stg_r1_addr s ON s.fact_id = l.fact_id
WHERE l.link_status <> 'verified';

-- 3) 新决定：仅暂存内事实（F001）拿到 addr_key
UPDATE shipment_addr_link
SET addr_key = (
        SELECT d.addr_key
        FROM addr_dim d
        JOIN addr_dim_extract_r1 e ON e.addr_text = d.addr_text
        JOIN stg_r1_addr s ON s.addr_dim_id = e.id
                           AND s.fact_id = shipment_addr_link.fact_id
        WHERE d.domain_id = 'REG-DOMAIN-1' AND d.source_id = 'SRC_REG'
    ),
    link_status = 'verified',
    decided_run = 'R1-verified',
    decided_at  = '2026-12-01T09:00:00Z'
WHERE fact_id IN (SELECT fact_id FROM stg_r1_addr);

-- 4) R1 快照
INSERT INTO shipment_addr_wide_snap
SELECT 'R1-verified', '2026-12-01T09:00:00Z',
       fact_id, doc_no, amount, addr_text, addr_source, geo_status, updated_at
FROM shipment_addr_wide;
