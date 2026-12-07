-- 07_reconcile.sql
-- 切换前后复查：合计、原事实 ID、外键完整性、决定时间线。

-- A. 合计复查：宽表 vs 每个历史快照版本，金额与行数必须逐版一致
SELECT 'wide_current' AS stage, COUNT(*) AS fact_rows, COALESCE(SUM(amount),0) AS amount_sum
FROM shipment_addr_wide
UNION ALL
SELECT snap_version, COUNT(*), COALESCE(SUM(amount),0)
FROM shipment_addr_wide_snap
GROUP BY snap_version
ORDER BY stage;

-- B. 原事实 ID 集合：宽表与链路表必须一一对应，无丢失无新增
SELECT w.fact_id, w.amount, l.link_status, l.addr_key, l.decided_run
FROM shipment_addr_wide w
LEFT JOIN shipment_addr_link l ON l.fact_id = w.fact_id
ORDER BY w.fact_id;

-- C. 暂不能抽取的行（缺位置）：明确可见、可交接、不持外键
SELECT fact_id, link_status, addr_text_at_decision, decided_run
FROM shipment_addr_link
WHERE link_status = 'unextractable';

-- D. 同文本不同域的验证键（证明文本不是键）
SELECT addr_key, addr_text, domain_id, source_id, first_seen_run
FROM addr_dim
WHERE addr_text = '园区路 8 号'
ORDER BY addr_key;

-- E. 决定时间线：现态 + 被取代的历史决定
SELECT fact_id, addr_key, link_status, decided_run, decided_at,
       NULL AS superseded_run
FROM shipment_addr_link
UNION ALL
SELECT fact_id, addr_key, link_status, decided_run, decided_at, superseded_run
FROM shipment_addr_link_history
ORDER BY fact_id, decided_run;

-- F. 外键完整性：任何非空 addr_key 必须能在维表命中
PRAGMA foreign_key_check;
