# test_daily_report — GitLab 流水线测试日报汇报过程

把同一 pipeline 已有的 `test_report_summary`（摘要）与 `test_report`（明细），
连同**按 job ID 归档的制品索引**（平台 / 逻辑运行 / 替代关系）汇合，
生成进入测试日报的平台栏、执行历史、待核明细与摘要核对。

这是对“汇报过程”的修复实现：核心对账逻辑不依赖网络，可用纯 JSON 夹具完整复现
题目中的 job 11 / 12 / 21 时间线。

## 汇报口径（与任务要求逐条对应）

- **摘要先发布、保留自己的口径**：`test_report_summary` 是 GitLab 按发布时点
  生成的快照，包内原样保存、原样渲染，绝不按明细重算或回改；摘要可以先于
  明细对账发布。见 `model.SummarySnapshot`、`reconcile._reconcile_summary`。
- **只有明确归到某次执行的明细才能计入平台**：每条 job 制品必须能在制品索引中
  按 `job_id` 找到 `(platform, logical_run)`；索引外 job 的制品转待核并告警。
  见 `ingest.ReportStore.ingest_job_report`。
- **只有套件名和用例名的条目留待核**：无 `job_id` 的明细进入
  `pending_verification`，即使与已归因条目同名也只给出“疑似同名”提示，
  不自动归因、不计入平台。见 `ingest.ReportStore.ingest_unattributed_item`。
- **平台栏采用各逻辑运行当前应采纳的执行**：按 `replaces` 把同一
  `(平台, 逻辑运行)` 组成替代链，采纳链头（最新替代执行），且要求其制品
  **齐件**。链头只有半份制品时，该逻辑运行标记 `awaiting_completion`
  （平台栏显示“待齐”，计数为 0）；上一执行只保留在替代链历史中。
  见 `reconcile._build_run_report` / `_build_platform_column`。
- **幂等与迟到数据**：同一 `(job_id, version)` 同内容重复投递识别为重复
  （指纹去重，计数不翻倍）；被替代 job 的完整制品迟到只更新该 job 的历史
  记录与处置，不改变链头采纳结果。报告构建是纯函数，重复构建结果一致。

## 四阶段场景（可执行验收）

`scenario_data/timeline.json` 驱动完整叙事，`scenario.run_scenario()`
逐阶段构建日报并运行 28 项检查：

| 阶段 | 输入 | 期望 |
| --- | --- | --- |
| `t0_first_summary` | 索引 11(Linux,失败)、21(Windows,通过)；两份 job 报告；摘要 #1（build_ids=[11] 1 败、[21] 全过） | Linux 采纳 11 且失败，Windows 采纳 21 通过；与首份摘要核对一致（一过一失败） |
| `t1_replacement_half` | 索引新增 12（Linux/build-check 替代 11，期望 build+check 两段）；job 12 成功但只有 check 半份 | Linux 平台栏转“待齐”、计数 0；`last_complete=11`；11 处置为已被替代留档历史，12 为头部未齐；Windows 仍通过；摘要 #1 未被回改 |
| `t2_complete` | job 12 齐件版本（build+check，4/4 通过） | Linux 采纳 12 通过，Windows 采纳 21 通过，两个平台各一条 |
| `t3_late_and_repush` | job 11 完整制品迟到（新版本，仍含失败用例）；再投一遍 job 12 同版；摘要 #2（build_ids=[12,21]，8/8 通过） | 11 只进历史；12 重投判为幂等重复（投递计数 2）；两平台仍各一条、合计 8 条用例；与摘要 #2 核对对齐 |
| `t4_unattributed` | 一条无 job 归属的 `check/linux-check-lint`（与 11、12 同名） | 单独进入待核，同名候选同时命中 11 与 12 但不自动归因；平台数字不变 |

运行自检：

```sh
.venv/bin/python -m test_daily_report.cli scenario            # 全部检查点
.venv/bin/python -m test_daily_report.cli scenario --print-report
```

## 运行测试

```sh
.venv/bin/python -m pytest -q -o addopts= test_daily_report/tests \
    tests/unit/test_test_daily_report.py
```

`tests/unit/test_test_daily_report.py` 还包含一个用 `responses` 模拟
GitLab API 的衔接测试，验证 `gitlab_source.fetch_pipeline_reports`
通过 python-gitlab 读取同一 pipeline 的两个既有端点。

## 用真实/自有数据构建日报

数据目录约定：

```
data-dir/
  artifact_index.json      # 按 job ID 归档的索引（也接受 index.json / job_id→条目 映射）
  summaries/*.json         # test_report_summary 原样响应，按文件名顺序作为快照
  jobs/<job_id>.json       # 每个 job 的归档制品（GitLab test_report 形状，或
                           #   {version, complete, expected_parts, parts:[{part, report}]} 分段包）
  unattributed.json        # 可选：无 job 归属的同名明细列表（或 {"items":[...]}）
```

```sh
.venv/bin/python -m test_daily_report.cli build --data-dir data-dir \
    --pipeline 62835 --format markdown --out daily-report.md
.venv/bin/python -m test_daily_report.cli build --data-dir data-dir --format json
```

从真实 GitLab 拉取同一 pipeline 的两个报告（索引/制品仍来自归档目录）：

```python
from test_daily_report.gitlab_source import build_client, fetch_pipeline_reports

client = build_client("https://gitlab.example.com", token=...)
reports = fetch_pipeline_reports(client, project_id="group/project", pipeline_id=62835)
# reports["summary"] / reports["detail"] 即两个既有接口的原始响应 dict
```

## 模块结构

- `model.py`：领域模型、平台名归一化、计数与结论。
- `index.py`：制品索引加载（多种 JSON 形态/字段别名）与替代链排序。
- `ingest.py`：载荷归一化、齐件判定、指纹去重、幂等投递、待核与摘要快照。
- `reconcile.py`：采纳规则、平台栏聚合、处置、同名提示与摘要核对。
- `render.py`：结构化 dict / JSON / 中文 Markdown 日报渲染。
- `gitlab_source.py`：python-gitlab 两个报告接口的薄适配层。
- `cli.py` / `__main__.py`：`scenario` / `build` / `gitlab` 子命令。
- `scenario.py` + `scenario_data/`：四阶段场景播放器与夹具。
- `tests/`：包内单元与场景测试。
