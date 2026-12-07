-- 05_r2_split.sql
-- R2：补一条外业调查来源，后到证据迫使原先待核对的同文本组拆开。

-- 1) 新来源先登记，再产生维度决定
INSERT INTO source_registry (source_id, source_name, trust_tier, received_at) VALUES
('SRC_SUR', '外业调查来源', 'survey', '2026-12-05T09:00:00Z');

-- 2) 同文本、不同域 => 新代理键 A002；F004 在调查域证实为 A003
INSERT INTO addr_dim
(addr_key, addr_text, domain_id, source_id, norm_text, addr_status, first_seen_run, verified_at) VALUES
('A002','园区路 8 号','SUR-DOMAIN-9','SRC_SUR','园区路8号','verified','R2-split','2026-12-06T10:00:00Z'),
('A003','旧桥南 3 号','SUR-DOMAIN-9','SRC_SUR','旧桥南3号','verified','R2-split','2026-12-06T10:00:00Z');
-- A001 与 A002 文本完全相同、验证键不同：证明文本不能当键。

-- 3) 旧决定入历史
INSERT INTO shipment_addr_link_history
(fact_id, addr_key, link_status, addr_text_at_decision, decided_run, decided_at,
 superseded_run, superseded_at)
SELECT fact_id, addr_key, link_status, addr_text_at_decision,
       decided_run, decided_at, 'R2-split', '2026-12-06T10:00:00Z'
FROM shipment_addr_link
WHERE fact_id IN ('F002','F004') AND link_status = 'pending';

-- 4) 新决定
UPDATE shipment_addr_link
SET addr_key = CASE fact_id WHEN 'F002' THEN 'A002' WHEN 'F004' THEN 'A003' END,
    link_status = 'verified',
    decided_run = 'R2-split',
    decided_at  = '2026-12-06T10:00:00Z'
WHERE fact_id IN ('F002','F004');

-- F003 保持 unextractable / addr_key NULL，交接不被堵；证据到达时只改这一行。

-- 5) R2 快照
INSERT INTO shipment_addr_wide_snap
SELECT 'R2-split', '2026-12-06T10:00:00Z',
       fact_id, doc_no, amount, addr_text, addr_source, geo_status, updated_at
FROM shipment_addr_wide;
