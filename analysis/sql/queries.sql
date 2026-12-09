-- =============================================================================
-- GSB1109-PERSONAL-62962 · 温度/能耗配对审计 · 真实两版查询套件
--
-- 运行方式：
--   * Datasette 网页/JSON：每条 SELECT 单独执行（Datasette 的 sql 参数一次一条），
--     分页用 /<db>/<table>.json?_size=N&_next=<游标> 跟随到终止；
--     全集导出用 /<db>/<table>.csv?_size=max。
--   * 本地复算：analysis/recompute.py（独立 Python 通道，不依赖本 SQL）。
--
-- 规范配对键：(device_id 设备, batch_no 运行批号, run_no 测次)
-- 规范有效性：audit_status='approved' 且 approved_at <= :cutoff（所查签发前）
--             且 (revoked_at IS NULL OR revoked_at > :cutoff)（未被撤销）。
-- 显示序号 display_seq 仅为页内顺序，不是配对键。
-- 下列 SQL 使用规范表名 temperature / energy；实库表名不同时替换即可
-- （recompute.py 的 schema 自动映射可直接吃真实库）。
-- =============================================================================

-- Q0 版本/状态盘点（先核对 schema 与实时选项） --------------------------------
SELECT 'temperature' AS side, audit_status, version, COUNT(*) AS n,
       MIN(approved_at) AS min_approved, MAX(approved_at) AS max_approved
FROM temperature GROUP BY audit_status, version
UNION ALL
SELECT 'energy', audit_status, version, COUNT(*),
       MIN(approved_at), MAX(approved_at)
FROM energy GROUP BY audit_status, version
ORDER BY side, audit_status, version;

-- Q1 规范配对全集 + 每层/总体有效对数与 Pearson（一条自包含语句） -------------
WITH temp_valid AS (
  SELECT t.*, ROW_NUMBER() OVER (
           PARTITION BY device_id, batch_no, run_no
           ORDER BY approved_at DESC, temp_id DESC) AS rn
  FROM temperature t
  WHERE audit_status = 'approved'
    AND approved_at <= :cutoff
    AND (revoked_at IS NULL OR revoked_at > :cutoff)
),
temp_pick AS (SELECT * FROM temp_valid WHERE rn = 1),
energy_valid AS (
  SELECT e.*, ROW_NUMBER() OVER (
           PARTITION BY device_id, batch_no, run_no
           ORDER BY approved_at DESC, energy_id DESC) AS rn
  FROM energy e
  WHERE audit_status = 'approved'
    AND approved_at <= :cutoff
    AND (revoked_at IS NULL OR revoked_at > :cutoff)
),
energy_pick AS (SELECT * FROM energy_valid WHERE rn = 1),
pairs AS (
  SELECT tp.model AS model,
         tp.temp_id    AS temp_record_id,
         ep.energy_id  AS energy_record_id,
         tp.version    AS temp_version,
         ep.version    AS energy_version,
         tp.correction_id AS temp_correction,
         ep.correction_id AS energy_correction,
         tp.value      AS t,
         ep.value      AS e
  FROM temp_pick tp
  JOIN energy_pick ep
    ON tp.device_id = ep.device_id
   AND tp.batch_no  = ep.batch_no
   AND tp.run_no     = ep.run_no
)
SELECT model,
       COUNT(*) AS valid_pairs,
       ROUND((COUNT(*)*SUM(t*e) - SUM(t)*SUM(e)) /
             SQRT((COUNT(*)*SUM(t*t) - SUM(t)*SUM(t)) *
                  (COUNT(*)*SUM(e*e) - SUM(e)*SUM(e))), 6) AS pearson_r,
       GROUP_CONCAT(temp_record_id || '↔' || energy_record_id, '; ') AS pair_anchor_ids
FROM pairs GROUP BY model
UNION ALL
SELECT 'ALL', COUNT(*),
       ROUND((COUNT(*)*SUM(t*e) - SUM(t)*SUM(e)) /
             SQRT((COUNT(*)*SUM(t*t) - SUM(t)*SUM(t)) *
                  (COUNT(*)*SUM(e*e) - SUM(e)*SUM(e))), 6),
       GROUP_CONCAT(temp_record_id || '↔' || energy_record_id, '; ')
FROM pairs;

-- Q2 逐对明细（可从原编号复算的配对清单；Datasette 分页导出此结果） -----------
WITH temp_valid AS (
  SELECT t.*, ROW_NUMBER() OVER (
           PARTITION BY device_id, batch_no, run_no
           ORDER BY approved_at DESC, temp_id DESC) AS rn
  FROM temperature t
  WHERE audit_status = 'approved' AND approved_at <= :cutoff
    AND (revoked_at IS NULL OR revoked_at > :cutoff)
),
temp_pick AS (SELECT * FROM temp_valid WHERE rn = 1),
energy_valid AS (
  SELECT e.*, ROW_NUMBER() OVER (
           PARTITION BY device_id, batch_no, run_no
           ORDER BY approved_at DESC, energy_id DESC) AS rn
  FROM energy e
  WHERE audit_status = 'approved' AND approved_at <= :cutoff
    AND (revoked_at IS NULL OR revoked_at > :cutoff)
),
energy_pick AS (SELECT * FROM energy_valid WHERE rn = 1)
SELECT tp.model, tp.device_id, tp.batch_no, tp.run_no,
       tp.temp_id AS temp_record_id, ep.energy_id AS energy_record_id,
       tp.version AS temp_version, ep.version AS energy_version,
       tp.value AS temperature, ep.value AS energy,
       tp.correction_id AS temp_correction, ep.correction_id AS energy_correction
FROM temp_pick tp
JOIN energy_pick ep
  ON tp.device_id = ep.device_id AND tp.batch_no = ep.batch_no AND tp.run_no = ep.run_no
ORDER BY tp.model, tp.device_id, tp.batch_no, tp.run_no;

-- Q3a 留档·没有一侧：温度有效而能耗缺失 ----------------------------------------
WITH temp_pick AS (
  SELECT * FROM (SELECT t.*, ROW_NUMBER() OVER (
           PARTITION BY device_id, batch_no, run_no ORDER BY approved_at DESC, temp_id DESC) rn
  FROM temperature t WHERE audit_status='approved' AND approved_at <= :cutoff
    AND (revoked_at IS NULL OR revoked_at > :cutoff)) WHERE rn=1),
energy_pick AS (
  SELECT * FROM (SELECT e.*, ROW_NUMBER() OVER (
           PARTITION BY device_id, batch_no, run_no ORDER BY approved_at DESC, energy_id DESC) rn
  FROM energy e WHERE audit_status='approved' AND approved_at <= :cutoff
    AND (revoked_at IS NULL OR revoked_at > :cutoff)) WHERE rn=1)
SELECT 'missing_energy_side' AS reason, tp.temp_id AS record_id, tp.device_id,
       tp.batch_no, tp.run_no, tp.version, tp.value
FROM temp_pick tp
LEFT JOIN energy_pick ep
  ON tp.device_id=ep.device_id AND tp.batch_no=ep.batch_no AND tp.run_no=ep.run_no
WHERE ep.energy_id IS NULL;

-- Q3b 留档·没有一侧：能耗有效而温度缺失（对称） --------------------------------
WITH temp_pick AS (
  SELECT * FROM (SELECT t.*, ROW_NUMBER() OVER (
           PARTITION BY device_id, batch_no, run_no ORDER BY approved_at DESC, temp_id DESC) rn
  FROM temperature t WHERE audit_status='approved' AND approved_at <= :cutoff
    AND (revoked_at IS NULL OR revoked_at > :cutoff)) WHERE rn=1),
energy_pick AS (
  SELECT * FROM (SELECT e.*, ROW_NUMBER() OVER (
           PARTITION BY device_id, batch_no, run_no ORDER BY approved_at DESC, energy_id DESC) rn
  FROM energy e WHERE audit_status='approved' AND approved_at <= :cutoff
    AND (revoked_at IS NULL OR revoked_at > :cutoff)) WHERE rn=1)
SELECT 'missing_temperature_side' AS reason, ep.energy_id AS record_id, ep.device_id,
       ep.batch_no, ep.run_no, ep.version, ep.value
FROM energy_pick ep
LEFT JOIN temp_pick tp
  ON tp.device_id=ep.device_id AND tp.batch_no=ep.batch_no AND tp.run_no=ep.run_no
WHERE tp.temp_id IS NULL;

-- Q4 留档·被撤销（两表合并） ---------------------------------------------------
SELECT 'temperature' AS side, temp_id AS record_id, device_id, batch_no, run_no,
       version, audit_status, revoked_at
FROM temperature
WHERE audit_status='revoked' OR (revoked_at IS NOT NULL AND revoked_at <= :cutoff)
UNION ALL
SELECT 'energy', energy_id, device_id, batch_no, run_no, version, audit_status, revoked_at
FROM energy
WHERE audit_status='revoked' OR (revoked_at IS NOT NULL AND revoked_at <= :cutoff);

-- Q5 留档·一侧同版本冲突（同键同版本多行且值不一致） ----------------------------
SELECT side, device_id, batch_no, run_no, version, n_rows, distinct_values, record_ids
FROM (
  SELECT 'temperature' AS side, device_id, batch_no, run_no, version,
         COUNT(*) AS n_rows, COUNT(DISTINCT value) AS distinct_values,
         GROUP_CONCAT(temp_id) AS record_ids
  FROM temperature
  WHERE audit_status='approved' AND approved_at <= :cutoff
  GROUP BY device_id, batch_no, run_no, version
  HAVING COUNT(*) > 1 AND COUNT(DISTINCT value) > 1
  UNION ALL
  SELECT 'energy', device_id, batch_no, run_no, version, COUNT(*),
         COUNT(DISTINCT value), GROUP_CONCAT(energy_id)
  FROM energy
  WHERE audit_status='approved' AND approved_at <= :cutoff
  GROUP BY device_id, batch_no, run_no, version
  HAVING COUNT(*) > 1 AND COUNT(DISTINCT value) > 1
);

-- Q6 原因一取证：A 型第二对 (DEV-A2,B0,R1) 的全部版本（含维修未签稿） ----------
-- 用 Datasette 分别以 _size=1/2/5 复现页大小改动前后的页顺序，记录先读到的行。
SELECT temp_id, device_id, model, batch_no, run_no, display_seq, value,
       version, audit_status, approved_at, correction_id, note
FROM temperature
WHERE device_id='DEV-A2' AND batch_no='B0' AND run_no='R1'
ORDER BY approved_at IS NULL, approved_at, version;

-- Q7 原因二取证：相同显示序号对应多台设备（display_seq 不可作键） ---------------
SELECT display_seq, COUNT(DISTINCT device_id) AS devices,
       GROUP_CONCAT(DISTINCT device_id) AS device_ids,
       GROUP_CONCAT(temp_id) AS record_ids
FROM temperature
GROUP BY display_seq
HAVING COUNT(DISTINCT device_id) > 1
ORDER BY display_seq;

-- Q8 原因三取证：补齐版相对旧冻结版新增的实际测次票 ----------------------------
-- 旧冻结能耗表以 energy_old 表示（旧报表重开维持旧样本，不得回填）。
SELECT ec.energy_id, ec.device_id, ec.batch_no, ec.run_no, ec.value,
       ec.approved_at, ec.note
FROM energy_current ec
LEFT JOIN energy_old eo
  ON ec.device_id=eo.device_id AND ec.batch_no=eo.batch_no
 AND COALESCE(ec.run_no,'')=COALESCE(eo.run_no,'')
WHERE eo.energy_id IS NULL;

-- Q9 旧版冻结样本的分层/总体相关（把 old_temperature/old_energy 换成旧版实表） --
WITH p_old AS (
  SELECT ot.model AS model, ot.value AS t, oe.value AS e
  FROM old_temperature ot
  JOIN old_energy oe
    ON ot.device_id=oe.device_id AND ot.batch_no=oe.batch_no AND ot.run_no=oe.run_no
  WHERE ot.audit_status='approved' AND oe.audit_status='approved'
)
SELECT model, COUNT(*) AS valid_pairs,
       ROUND((COUNT(*)*SUM(t*e)-SUM(t)*SUM(e)) /
             SQRT((COUNT(*)*SUM(t*t)-SUM(t)*SUM(t)) *
                  (COUNT(*)*SUM(e*e)-SUM(e)*SUM(e))), 6) AS pearson_r
FROM p_old GROUP BY model
UNION ALL
SELECT 'ALL', COUNT(*),
       ROUND((COUNT(*)*SUM(t*e)-SUM(t)*SUM(e)) /
             SQRT((COUNT(*)*SUM(t*t)-SUM(t)*SUM(t)) *
                  (COUNT(*)*SUM(e*e)-SUM(e)*SUM(e))), 6)
FROM p_old;

-- Q10 歧义单列：同一签批口径下互斥且同权的来源更正 ------------------------------
SELECT correction_id, target_table, target_record_id, field, proposed_value,
       caliber, weight, authority, status
FROM correction_register
WHERE caliber=:caliber AND status='approved'
ORDER BY target_record_id, correction_id;
-- 对每个分支用 proposed_value 替换目标值后重跑 Q1；任一分支改变 n/层符号/总体
-- 方向时，把该分支与已确定结果分列于报告“未决歧义”一节，不得静默二选一。
