-- 03_r1_stage.sql
-- R1 第 1 段：只把“已证样本”放进暂存表，未证实/缺位置的行一律不进暂存。

DROP TABLE IF EXISTS stg_r1_addr;
CREATE TABLE stg_r1_addr (
    fact_id   TEXT NOT NULL,
    addr_text TEXT NOT NULL
);

INSERT INTO stg_r1_addr (fact_id, addr_text)
SELECT fact_id, addr_text
FROM shipment_addr_wide
WHERE geo_status = 'confirmed'
  AND addr_text IS NOT NULL AND trim(addr_text) <> '';
-- 结果：仅 F001。F002 与 F001 同文本但 geo_status='pending'，被挡在暂存外。
