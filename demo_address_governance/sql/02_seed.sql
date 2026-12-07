-- 02_seed.sql : T0 现状 —— 旧宽表 + 首个已登记来源

INSERT INTO source_registry (source_id, source_name, trust_tier, received_at) VALUES
('SRC_REG', '登记册来源', 'register', '2026-11-01T09:00:00Z');

-- 事实行：
-- F001/F002 同文本，但只有 F001 在登记册中被证实；F002 待核对
-- F003 缺定位文本，不能抽取
-- F004 自由填写、位置待核对
INSERT INTO shipment_addr_wide
(fact_id, doc_no, amount, addr_text, addr_source, geo_status, updated_at) VALUES
('F001','DOC-1001',100,'园区路 8 号','SRC_A','confirmed','2026-11-20T10:00:00Z'),
('F002','DOC-1002',200,'园区路 8 号','SRC_A','pending',  '2026-11-21T10:00:00Z'),
('F003','DOC-1003',300,NULL,          'FREEFORM','pending','2026-11-22T10:00:00Z'),
('F004','DOC-1004',400,'旧桥南 3 号','FREEFORM','pending','2026-11-23T10:00:00Z');

-- 链路初始态：全部待核对 / 不可抽取，addr_key 一律 NULL
INSERT INTO shipment_addr_link (fact_id, addr_key, link_status, addr_text_at_decision, decided_run, decided_at)
SELECT fact_id, NULL,
       CASE WHEN addr_text IS NULL OR trim(addr_text) = '' THEN 'unextractable'
            ELSE 'pending' END,
       addr_text, 'R0-baseline', '2026-11-25T08:00:00Z'
FROM shipment_addr_wide;

-- T0 历史快照（表内快照 + 库外 .backup 文件双保险）
INSERT INTO shipment_addr_wide_snap
SELECT 'R0-baseline', '2026-11-25T08:00:00Z',
       fact_id, doc_no, amount, addr_text, addr_source, geo_status, updated_at
FROM shipment_addr_wide;
