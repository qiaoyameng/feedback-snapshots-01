-- 06_views.sql
-- 旧读者视图：直接落在原宽表上，抽取前后返回结构完全一致。
CREATE VIEW IF NOT EXISTS v_shipment_legacy AS
SELECT fact_id, doc_no, amount, addr_text, addr_source, geo_status, updated_at
FROM shipment_addr_wide;

-- 新读者视图：LEFT JOIN，未证实/不可抽取行照样出现，addr_key 为 NULL。
CREATE VIEW IF NOT EXISTS v_shipment_governed AS
SELECT w.fact_id,
       w.doc_no,
       w.amount,
       w.addr_text,
       w.addr_source,
       l.link_status,
       l.addr_key,
       d.domain_id,
       d.source_id   AS addr_source_id,
       l.decided_run,
       l.decided_at
FROM shipment_addr_wide w
LEFT JOIN shipment_addr_link l ON l.fact_id = w.fact_id
LEFT JOIN addr_dim d           ON d.addr_key = l.addr_key;
