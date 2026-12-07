# GSB1109-PERSONAL-62853 交付索引：同名 `sites` 来件换版重放对账

任务：两个都叫 `sites` 的 SQLite 来件编号重叠、列序不同；一个来源换版重排列，
另一个换版把旧站拆成两个分区；同名库复用后部分已导入行对不回来源。要求用
sqlite-utils 附库查询核实实际版次/列映射/粒度，事实可追真实原行，维度只在证据
充分时合并，部分完成不得覆盖上次对账；交付两个轻量来件与换版前后结果，并一次
同时重放，库中可查实际使用的两份版本、每次真正追加的维度、待核对引用。

**结论：已全部实现并通过 11 项库内断言 + 10 个 pytest 端到端测试 + 29 个仓库基线测试。**
复现：`.venv/bin/python sites_task/sites_reconcile.py all`（退出码 0）。

## 需求 → 证据

| 要求 | 交付位置 | 关键内容 |
| --- | --- | --- |
| 两个轻量来件（同名 `sites`、编号重叠、列序不同） | `deliverables/inbox_a/sites.sqlite`、`deliverables/inbox_b/sites.sqlite` | 各 16 KB；表 `sites` + `_source_manifest`；A/B 裸编号 1、2 重叠 |
| 一个来源重排 | `deliverables/inbox_a/sites.sqlite`（`A-2.0`） vs `deliverables/editions/a/sites-v1.sqlite`（`A-1.0`） | 列序 `site_id,site_name,region,opened_at` → `region,site_name,site_id,opened_at,tier`；映射表记录 `site_id` 序位 1→3（delta +2） |
| 另一个来源拆分 | `deliverables/inbox_b/sites.sqlite`（`B-2.0`） vs `deliverables/editions/b/sites-v1.sqlite`（`B-1.0`） | 旧站 1 拆 `P1`(rowid 101, 60) + `P2`(rowid 102, 40)，合计 100 = 旧容量；站 2 为 `MAIN`(rowid 201, 40) |
| 换版前后结果 | `deliverables/results/snapshots/before_swap.db`、`after_swap.db`；`deliverables/results/exports/before_swap/`、`after_swap/`；`deliverables/results/reports/replay_report.md` | 前：仅 `before_swap` run，5 个站点维度、0 分区；后：两 run，6 站点 + 3 分区 |
| 同时重放一次 | 主库 `deliverables/results/warehouse/sites_reconcile.db` 的 `run` 表 `phase='simultaneous_replay'` | 同一进程同一连接 `attach feed_a/feed_b`，一次原子事务处理两份实际版本 |
| 实际使用的两份版本 | 表 `source_version` / 视图 `v_run_versions` | 最终 run 恰为 `A=A-2.0(site,4行)`、`B=B-2.0(site_partition,3行)`，含路径、文件/载荷 SHA256、`PRAGMA table_info` 列序指纹 |
| 列映射与粒度核实 | 表 `column_mapping`；`sites_reconcile.py` 的 `inspect_source()`（`Database.attach` + `PRAGMA <alias>.table_info(sites)`） | 0 列未映射；按列名/别名字典映射，不按位置猜义；粒度由清单 + 列结构 + 行键判定 |
| 每份事实追到真实原行 | 表 `lineage`（15 条） | 每个维度行至少一条血缘，含 `source_path/edition_id/source_rowid/source_values_json/role`；如 `dim_partition B:1:P1 → B-2.0 sites rowid 101` |
| 每次真正追加的维度 | 表 `run_append` / 视图 `v_appended_dims` | 换版前追加 `A:1,A:2,A:3,B:1,B:2`；同时重放真正追加 `A:4,B:1:P1,B:1:P2,B:2:MAIN`；`A:1-3` 为 `enriched`，`B:1-2` 为 `rollup_confirmed` 复用 |
| 只合并证据足以认同的范围 | 表 `dimension_decision`、`dim_site.partition_capacity_sum/evidence_note` | 复用需自然键 + 核心属性一致；拆分归并需容量守恒 + 区域一致 + 名称前缀；冲突记 `conflict_pending` 不覆盖 |
| 待核对引用 | 表 `pending_ref` / 视图 `v_pending_open`（8 条 open） | 跨源裸编号重叠 4 条（前后两 run 各 2）；事故库列槽位错位 3 条（legacy_rowid 6/7/8 → A-2.0）；无来源行 1 条（legacy_rowid 12 `Ghost Yard`） |
| 对不回来源的旧导入 | `deliverables/incident/sites.db`（事故同名库，12 行 + `_legacy_job_log`）；表 `legacy_trace` | 逐行对四个真实版次候选取证：`exact_tuple` 8、`value_set_reorder` 3、`none` 1 |
| 部分完成不覆盖上次对账 | 表 `reconciliation_version` + `current_reconciliation`；`run_phase(..., inject_failure=True)` 自检与 `test_failed_run_rolls_back_and_keeps_last_reconciliation` | 全量写入在单个 `Database.atomic()` 内；注入失败后指针/计数/校验和与上次成功对账完全一致 |
| 可复跑/幂等 | `sites_task/sites_reconcile.py`、`sites_task/run.sh`、`sites_task/test_sites_reconcile.py` | 重放同一对来件新增 appended=0；`selfcheck` 含同路径换版 A-1.0→A-2.0 的哈希/列序识别 |

## 直接查询

```sh
# 四类头条事实（sqlite-utils CLI）
.venv/bin/sqlite-utils query deliverables/results/warehouse/sites_reconcile.db \
  "SELECT source_code, edition_id, grain, row_count, column_order_json FROM v_run_versions
   WHERE run_id=(SELECT value FROM task_meta WHERE key='final_run_id')" --table

.venv/bin/sqlite-utils query deliverables/results/warehouse/sites_reconcile.db \
  "SELECT run_id, target_table, dim_key, action FROM run_append WHERE action='appended' ORDER BY append_id" --table

.venv/bin/sqlite-utils query deliverables/results/warehouse/sites_reconcile.db \
  "SELECT ref_type, subject, confidence FROM v_pending_open ORDER BY ref_id" --table

# 附库直接核实当前来件真实列序与原行
.venv/bin/sqlite-utils query deliverables/results/warehouse/sites_reconcile.db \
  "SELECT rowid AS src_rowid, partition_code, parent_site_id, capacity FROM feed_b.sites ORDER BY rowid" \
  --attach feed_b deliverables/inbox_b/sites.sqlite --table
```

完整说明见 `sites_task/README.md`；逐行证据与断言输出见
`deliverables/results/reports/verification.md` 与 `deliverables/results/reports/replay_report.md`。
