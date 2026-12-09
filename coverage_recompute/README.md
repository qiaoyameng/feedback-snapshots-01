# 人群覆盖率两版复算（Joblib 并行）

本目录把题目中的人群覆盖率复算落地为一个可运行、可验证的流水线：用仓库自带的
`joblib.Parallel` / `joblib.delayed` 作为**并行结果消费入口**，在新的 Joblib
并行设置下原样复算 2025 年 7 月签发版（去年基线），并产出按 8 月迟到资格更正
回溯计算的新表，同时保留两版可直接比较的结果与跨配置不变性证据。

## 业务口径

- 每条登记（`data/registrations.csv`）含稳定成员编号 `member_id`、统计所属日
  `stat_date`、登记发生号 `registration_no`、资料入档时刻 `archived_at`、
  站号 `station_id` 与状态 `status`；两站重复登记通过相同业务键
  `business_key` 标识。
- 资格规则（`data/eligibility_rules.csv`）含适用日期 `applicable_from` 与
  公布时刻 `published_at`；成员级资格变化以审批记录
  （`data/approval_records.csv`）为准，记录生效日 `effective_date`、审批时刻
  `approved_at` 与入档时刻 `archived_at`。
- 报表版本（`data/report_versions.json`）由截止时刻 `cutoff_at` 定义：
  - `2025-07-ISSUED`：截止 `2025-07-31T23:59:59`，只含此前入档的登记/规则/
    审批/回执；8 月才入档的撤销审批不可见。
  - `2025-08-CORRECTED`：截止 `2025-08-31T23:59:59`，包含
    `APR-20250812-M1001-REVOKE`（M-1001 资格自 **2025-07-03** 起撤销，
    2025-08-12 入档）以及 8 月才入档的 M-1008 登记。
- 分母：统计日样本（当日有有效登记的成员）中，按版本可见规则与审批判定为
  合格的**去重成员**；同一成员在两个站的相同有效登记只计一人。
- 分子：合格成员中当日存在服务回执（`data/service_receipts.csv`）者；
  合格成员当天只计一次。
- 更正回溯：8 月更正版按审批记录的生效日把 M-1001 移出 `2025-07-03` 起各日
  的分子与分母；`2025-07-02`（生效日之前）的登记照常参与。

## 演练场景的预期结果

| 统计日 | 7 月签发版（分母/分子/覆盖率） | 8 月更正版（分母/分子/覆盖率） | 关键变化 |
| --- | --- | --- | --- |
| 2025-07-01 | 2 / 1 / 50.00% | 2 / 1 / 50.00% | M-1002 两站重复登记合并为一人 |
| 2025-07-02 | 3 / 2 / 66.67% | 3 / 2 / 66.67% | M-1001 的 7 月 2 日登记两版均参与 |
| 2025-07-03 | **4 / 3 / 75.00%** | **3 / 2 / 66.67%** | M-1001 同时移出分子与分母 |
| 2025-07-04 | 2 / 2 / 100.00% | 2 / 1 / 50.00% | M-1001 撤销移出；M-1008 迟到登记入分母 |
| 2025-07-05 | 3 / 2 / 66.67% | 2 / 1 / 50.00% | M-1001 撤销移出 |

7 月 3 日 M-1001 的两条登记 `REG-0703-1001-A`（ST-01）与
`REG-0703-1001-B`（ST-02）在主配置（按站分 2 片）下分别落在 shard 0 与
shard 1；当日只有 ST-01 的服务回执 `SVC-0703-1001-A`。并行 worker 只回传
事实行，消费端按 `(stat_date, member_id)` 全局合并，因此跨分片重复不会
双计，单站回执也足以让该成员进入 7 月版分子。

## 运行

仓库根目录（使用仓库自带 `.venv` 即可，joblib 以可编辑方式指向本仓库）：

```sh
# 主复算：两版报表 + 对比 + 不变性矩阵 + 演练断言，产物写入 output/
.venv/bin/python run_coverage_recompute.py

# 等价模块入口，可调整主并行进程数
.venv/bin/python -m coverage_recompute.cli --n-jobs 4

# 运行回归测试（含 7 种并行配置的指纹一致性矩阵）
.venv/bin/python -m pytest coverage_recompute/tests -q
```

不依赖 pandas；仅使用标准库与仓库内 `joblib`。

## 并行与确定性设计

- 入口：`coverage_recompute/engine.py` 的 `consume_shards()` 直接调用
  `joblib.Parallel(...)` 与 `joblib.delayed(process_shard)`；默认
  `return_as="list"`（有序消费），矩阵中另用
  `return_as="generator_unordered"`（完成序消费）。
- 分片位置可换：`station` / `round_robin` / `hash`（带 seed）/
  `pair_split`（强制演练两记录分居两片）/ `pair_together`（强制同片）。
- 进程数覆盖 `n_jobs=1/2/3/4`；两个矩阵配置在 worker 内加入按分片变化的
  延迟，强制改变分片完成先后。
- 归并是键控集合合并，引用列表排序，输出行按稳定键排序；每份产物计算
  规范化 JSON 的 SHA-256 指纹。矩阵对每个配置、每个版本比对三份指纹与
  串行直接归并基线（`compute_report_serial`）。

## 产物（`output/`）

- `july_issued/coverage_by_day.csv`、`members_by_day.csv`、
  `source_records.jsonl`、`report_manifest.json`：7 月签发版覆盖率表、
  逐成员名单（含来源引用与判定依据）、每日入档来源记录、并行清单与指纹。
- `august_corrected/`：8 月更正版同构四件套。
- `comparison/version_comparison_by_day.csv`：两版逐日分母/分子/覆盖率与
  进出名单、变化百分点。
- `comparison/member_version_comparison.csv`：两版全量“统计日×成员”对照。
- `comparison/member_changes_only.csv`：仅发生变化的成员格（含变化类型）。
- `comparison/version_diff.json`：完整结构化差异。
- `invariance/invariance_matrix.json`：配置矩阵、各配置指纹、与串行基线的
  一致性、每格覆盖率快照、worker pid 与分片放置。
- `drill_checks.json`：题目演练要点的机读断言（9 项）。
- `results.json`：本次主复算汇总；`SUMMARY.md`：中文结果总览。

## 代码结构

- `coverage_recompute/dataio.py`：CSV/JSON 装载、报表截止可见性过滤。
- `coverage_recompute/engine.py`：分片规划、Joblib 任务与消费、归约与
  资格判定、两版对比、不变性矩阵、演练断言。
- `coverage_recompute/reporting.py`：CSV/JSONL/JSON/Markdown 产物写出。
- `coverage_recompute/cli.py` 与仓库根 `run_coverage_recompute.py`：入口。
- `coverage_recompute/tests/test_coverage_recompute.py`：回归与不变性测试。

本目录不修改 `joblib/` 包任何源码，仅以其公开并行 API 作为复算入口。
