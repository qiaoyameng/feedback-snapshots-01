# GSB1109-PERSONAL-62853 — 同名 `sites` 来件换版重放与对账

两个 SQLite 来件文件名都叫 `sites.sqlite`、表名都是 `sites`，编号重叠、列顺序不同；
其中来源 A 换版后**重排列顺序**，来源 B 换版后**把旧站拆成两个分区**。旧流程复用同名库、
按位置写入且无来源血缘，导致部分已导入行对不回真实原行。

本目录用 sqlite-utils 附库查询核实**实际版次、列映射、站点粒度**，把每份输入事实
追到真实 `rowid`；维度复用只在证据充分时合并；每次重放是一个原子事务，部分失败整体
回滚，不覆盖上一次已提交的对账指针。

## 一键复现

```sh
cd <workspace 根目录>
.venv/bin/python sites_task/sites_reconcile.py all
# 或： ./sites_task/run.sh
```

`all` 依次执行：生成来件 → 换版前重放（R-BEFORE）→ 换版后两份当前来件**同时重放**
（R-SIM，附库核实 + 事故库取证）→ 快照/CSV/Markdown/JSON 报告 → 11 项断言 →
临时目录自检（失败回滚、幂等、换版识别）。退出码 0 表示全部通过。

也可分步：

```sh
.venv/bin/python sites_task/sites_reconcile.py build     # 只生成来件/事故库
.venv/bin/python sites_task/sites_reconcile.py replay     # 重建仓库并跑两阶段
.venv/bin/python sites_task/sites_reconcile.py verify     # 只读断言 + 写 verification.md
.venv/bin/python sites_task/sites_reconcile.py selfcheck  # 三项原子性/幂等/换版自检
.venv/bin/python -m pytest -q sites_task/test_sites_reconcile.py
```

## 交付物

- 两个轻量来件（本次同时重放实际使用的两份版本，均为 16 KB 量级）：
  - `deliverables/inbox_a/sites.sqlite` — 来源 A `A-2.0`，列序
    `region, site_name, site_id, opened_at, tier`（相对 `A-1.0` 的
    `site_id, site_name, region, opened_at` 发生重排，新增 `tier` 与 4 号站）。
  - `deliverables/inbox_b/sites.sqlite` — 来源 B `B-2.0`，分区粒度
    `partition_id, partition_code, parent_site_id, partition_name, zone_code, capacity`；
    旧站 1 拆为 `P1`(60)+`P2`(40)=100，与 `B-1.0` 旧容量守恒；旧站 2 保留 `MAIN`(40)。
- 换版前版本（复现“换版前后结果”）：
  - `deliverables/editions/a/sites-v1.sqlite`（`A-1.0`）
  - `deliverables/editions/b/sites-v1.sqlite`（`B-1.0`）
- 事故现场同名库：`deliverables/incident/sites.db`（表 `sites` 12 行无血缘原始槽位 +
  `_legacy_job_log` 5 条作业记录，含换版窗口与一次非原子局部写入）。
- 对账主库：`deliverables/results/warehouse/sites_reconcile.db`（核心查询都在这里）。
- 换版前后快照：`deliverables/results/snapshots/before_swap.db`、`after_swap.db`。
- 报告与导出：`deliverables/results/reports/replay_report.md`、`replay_report.json`、
  `verification.md`；`deliverables/results/exports/` 下为全表与分阶段 CSV。

## 库里可查的四类事实

```sql
-- 1) 实际使用的两份版本（版次取自来件内 _source_manifest + 文件哈希 + PRAGMA 列序，
--    不信文件名/附库别名）
SELECT source_code, edition_id, grain, row_count, file_sha256, column_order_json
FROM v_run_versions
WHERE run_id = (SELECT value FROM task_meta WHERE key='final_run_id');

-- 2) 列映射（按列名/别名；含与上一版的序位变化证据）
SELECT source_code, source_ordinal + 1 AS position, source_column,
       canonical_field, match_method, mapping_note
FROM column_mapping WHERE run_id = (SELECT value FROM task_meta WHERE key='final_run_id')
ORDER BY source_code, source_ordinal;

-- 3) 每次真正追加的维度（action='appended' 才是新维度行；
--    reused/enriched/rollup_confirmed 是证据复用，不新增维度）
SELECT run_id, target_table, dim_key, action, detail
FROM run_append ORDER BY append_id;

-- 4) 待核对引用
SELECT ref_type, subject, status, confidence, evidence_json
FROM v_pending_open ORDER BY ref_id;

-- 血缘：任一维度行 -> 来源文件/版次/真实 rowid/原行值
SELECT dim_table, dim_key, source_code, edition_id, source_rowid, role, source_values_json
FROM lineage ORDER BY lineage_id;

-- 对账指针（只有整笔事务成功才推进；失败 run 随原子块回滚）
SELECT r.recon_id, r.run_id, r.phase, r.checksum, c.recon_id AS current_pointer
FROM reconciliation_version r JOIN current_reconciliation c ON c.id = 1;
```

sqlite-utils 附库核实的等价操作（`sites_reconcile.py` 内实际使用）：

```python
from sqlite_utils import Database
db = Database("deliverables/results/warehouse/sites_reconcile.db")
db.attach("feed_a", "deliverables/inbox_a/sites.sqlite")  # 签名: attach(alias, filepath)
db.attach("feed_b", "deliverables/inbox_b/sites.sqlite")
db.execute("PRAGMA feed_a.table_info(sites)").fetchall()   # 真实列序/类型/PK
list(db.query("SELECT rowid AS src_rowid, * FROM feed_a.sites ORDER BY rowid"))
```

## 对账规则（证据门）

- 维度自然键含来源：`dim_site` 用 `source_code:source_site_id`（如 `A:1`、`B:1`），
  `dim_partition` 用 `source_code:parent_site_id:partition_code`（如 `B:1:P1`）。
  两来源裸编号 1/2 重叠只登记 `cross_source_id_overlap` 待核对，**绝不跨源合并**。
- 同来源换版复用：自然键命中且核心属性一致才 `reused_evidence`；旧字段为空、新版
  带来（如 A 的 `tier`）记 `enriched_evidence`；属性冲突记 `conflict_pending`，
  保留上次对账值不覆盖。
- 拆分归并父站：分区按父站聚合，需同时满足容量守恒（60+40=100）、区域一致、
  分区名前缀一致，才记 `parent_rollup_confirmed` 并复用 `B:1/B:2` 父维度；
  否则挂 `split_rollup_mismatch`。
- 事故库 12 行逐行与四个真实版次候选比对：`exact_tuple` 8 行、
  `value_set_reorder` 3 行（A-2.0 内容被按 A-1.0 旧列序槽位写入，可追但错位）、
  `none` 1 行（`legacy_rowid=12` 的 Ghost Yard，挂 `legacy_unresolved`）。
- 每次 `run_phase` 的全部写入（run/版本/映射/维度/决策/血缘/追加/待核对/取证/
  对账指针）在单个 `Database.atomic()` 事务内提交；`--inject-failure` 自检证明
  中途异常时指针、计数与校验和与上次成功对账完全一致。
