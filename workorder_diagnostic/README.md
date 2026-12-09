# 工单时效诊断（Datasette 可重开诊断包）

题号：`GSB1109-PERSONAL-62964`。场景：工单面板“已结耗时变短、值班反映在途更多”，
根因是**发布版本的双截止时点**与**迟到证据票**未被旧查询区分。本包用一套可幂等重建的
SQLite + Datasette 诊断库，把**迟签票、被排除的在途、真正的已结耗时**三类事实分开，
并保留每个发布版本当时实际采用的票证。

所有命令默认在仓库根目录（本文件的上两级，即 Datasette 工作区根）执行。
构建与探针只用 Python 标准库（`python3` 即可）；启动 Datasette 使用仓库自带
`.venv`（Datasette 1.0a44，已以可编辑方式安装）。

## 一分钟验收

```sh
# 1) 从 data/source/*.csv 幂等重建主库与三个部门分片（仓库内已附带构建好的库，可跳过）
.venv/bin/python workorder_diagnostic/bin/build_diagnostic.py

# 2) 独立验收探针：15 项对照全部 PASS（含临时副本上的局部复查不变性）
.venv/bin/python workorder_diagnostic/bin/verify_probe.py

# 3) 启动 Datasette 诊断台（http://127.0.0.1:8001/workorder）
bash workorder_diagnostic/bin/serve.sh
```

不开浏览器、不绑端口也能验证 Datasette 接线（本环境沙箱禁止 bind 端口，复核者可直接用）：

```sh
.venv/bin/datasette serve workorder_diagnostic/data/workorder_diagnostic.db \
  --metadata workorder_diagnostic/metadata.json \
  --plugins-dir workorder_diagnostic/datasette_plugin \
  --get /workorder
```

自动化测试（含以 ASGI 直连驱动真实 Datasette 的端到端用例，无需端口）：

```sh
.venv/bin/python -m pytest workorder_diagnostic/tests/ -q -o addopts=
# 8 passed
```

## 题面 worked example 的固定答案

| 工单 | 版本 | 业务截止 | 证据截止 | 结论 | 关键数字 | 本版真实状态票 |
|---|---|---|---|---|---|---|
| `WO-20261201-007`（A，周二办 2 小时、周三 09:00 重开） | `R1` `REL-20261202-NOON`（12-02 午间签发旧版） | 2026-12-02 12:00 | 2026-12-02 12:00 | 真正已结 | 已结段 **120 分钟**，在途 0 | `TKT-A-ISSUE1`（周二办结签发）；重开票 `TKT-A-REOPEN` 14:20 才到，**未采用** |
| 同上 A | `R2` `REL-20261202-SUPP`（同一业务时点补齐版） | **2026-12-02 12:00（与 R1 相同）** | 2026-12-03 18:00 | 在途 | 历史已结段仍为 **120**；周三 09:00→12:00 在途 **180 分钟（3 小时）** | 新增采用 `TKT-A-REOPEN`（重开票） |
| `WO-20261201-014`（B，实际已结、审核证明迟到） | `R1` | 2026-12-02 12:00 | 2026-12-02 12:00 | 已办结待审核 | 真正已结 **0**；已办段 220 分钟 | `TKT-B-ISSUE`（PENDING_AUDIT）；缺 `AUDIT_PROOF:TKT-B-AUDIT`（12-03 10:15 到，晚签发 1335 分钟） |
| 同上 B | `R2` | 2026-12-02 12:00 | 2026-12-03 18:00 | 真正已结 | **220 分钟** | 采用迟到的 `TKT-B-AUDIT` 审核证明 |
| 任意 | `R3` `REL-20261125-EVENING`（另一时间段旧版） | 2026-11-25 18:00 | 2026-11-25 18:30 | 独立口径 | E=`WO-20261125-005` 真结 80；F=`WO-20261124-011` 真结 150；A 当时尚未接收=`NOT_OPENED` | R3 快照摘要与 R1/R2 互不相同且冻结 |

面板症状桥（`v_panel_bridge` / 罐头查询 `panel_bridge`）把值班观察量化：

- 旧查询 `v_legacy_current_panel` 只读 `raw_status` 中 `current_status='CLOSED'` 的 12 单，
  合计 `1965` 分钟；重开的 A（当前 `REOPENED`）被整条剔除——它周二的 120 分钟已结
  不再进入面板，**已结耗时因此变短**。
- 同一周三 12:00 业务时点：R1 证据口径下在途仅 `500` 分钟（D/I/M 三张开场票齐备的段），
  被排除的 A 重开段另有 `180` 分钟；R2 补齐后在途 `680 = 500 + 180`，
  **在途反而更多**正是这张迟到重开票。
- B 的 220 分钟在 R1 不算“真正已结”（审核证明缺失），R2 才计入真结；
  它与 A 的“真在途”是两类不同事实，诊断用 `state_class` 严格区分。

## Datasette 界面与查询入口

启动 `bash workorder_diagnostic/bin/serve.sh [端口]`（默认 8001）后：

- 诊断台页面：<http://127.0.0.1:8001/workorder>（发布切换、KPI、A/B 跨版本对照、
  迟签/被排除在途/真正已结三张镜头表，票号均链接到 Datasette 票证行页）
- 诊断库首页：<http://127.0.0.1:8001/workorder_diagnostic>
- 罐头查询（metadata 中定义，由随包插件在 1.0a44 启动时注册为 stored queries）：
  - `key_cases_compare` — A/B 跨版本对照
  - `panel_bridge` — 面板症状桥（一行归因）
  - `late_tickets` — 迟签票与相对签发延迟分钟
  - `excluded_intransit` — 被排除的在途段
  - `true_closed_duration` — 真正已结耗时
  - `ticket_provenance?order_id=WO-20261201-007` — 单工单逐版本票证追溯
  - `panel_reconciliation` — 旧查询 vs R1/R2/R3
  - `legacy_current_panel` — 旧查询语义复刻（仅当前 CLOSED）
  - `release_board` / `release_summary` / `segment_detail`

JSON 接口示例：
`/workorder_diagnostic/key_cases_compare.json?_shape=array`；
诊断台数据 API：`/workorder/api?release=REL-20261202-NOON`。

命令行单工单追溯（不启动服务）：

```sh
.venv/bin/python workorder_diagnostic/bin/query_order.py WO-20261201-007
.venv/bin/python workorder_diagnostic/bin/query_order.py WO-20261201-014 --json
```

## 双截止数据模型

- `releases`：每个发布一行，含 `business_cutoff_at`（业务截止）、
  `evidence_cutoff_at`（证据截止）、`signed_at`（发布签发）、`supplement_of`
  （R2 指向 R1，二者业务截止相同）。
- `raw_receiving`（上周接收表，含 W47/W48/W49 周标签）与 `raw_status`
  （2026-12-10 导出的现有状态表）原样入库；A、B 在两张表中都能按 `order_id` 查到。
- `tickets`：统一票证台账。每张票有两个时间：`biz_at`（票所记载业务事实时间）与
  `evidence_at`（证据到达/入池时间）；类型包括 `RECEIPT` 接收票、`PROMISE` 承诺时限票、
  `SEGMENT_HANDLE` 办理段票、`ORDER_ISSUE` 签发/办结票、`REOPEN_REISSUE` 重开票、
  `AUDIT_PROOF` 审核证明、`STATUS_ROW` 状态表行票、`NOTE` 过程票。
- `segments` + `commitments`：办理段（首次/重开）与版本化承诺时限
  （D03 的 240→180 调整由 `TKT-CMT-D03-OLD/NEW` 两张公示票确立）；
  段端点由票载 `seg_start_at/seg_end_at` 按截止时点重建，开放段时长 =
  业务截止 − 段开始。
- 快照表（构建时物化、带 `row_digest`）：`snap_order_state`（每发布×工单的状态分类与
  已结/在途/真结分钟、SLA、缺证、采用票 JSON）、`snap_segment_state`
  （每发布×段是否被证据支持、计入时长、排除原因）、`snap_ticket_usage`
  （每发布×票×用途的 `ADMITTED / LATE_AFTER_EVIDENCE_CUTOFF / ADMITTED_FUTURE_BUSINESS`
  决策）、`snap_release_metrics` 与 `release_manifest`（整版快照摘要）。
- 视图即诊断口径：`v_release_board`、`v_release_segments`、`v_ticket_provenance`、
  `v_late_tickets`、`v_excluded_intransit`、`v_true_closed_duration`、
  `v_key_cases`、`v_legacy_current_panel`、`v_panel_reconciliation`、`v_panel_bridge`、
  `v_release_summary`。

判定规则要点：发布只承认 `evidence_at <= evidence_cutoff_at` 的票；业务状态与段时长
只取 `biz_at/段端点 <= business_cutoff_at` 的事实。需审核证明的工单
（`work_orders.closure_audit_required=1`，如 B）在本版没有已承认的 `AUDIT_PROOF`
时判 `CLOSED_PENDING_AUDIT`，不计入真正已结；出现 `REOPENED` 状态票则工单判 `IN_TRANSIT`，
即使更早的版本里它曾 CLOSED（A 的 R1→R2 翻转即此机制）。

## 局部复查与旧版不可变

`bin/local_recheck.py` 演示题面要求的“局部复查”：读取
`data/review/recheck_d01_20261210.csv`（仅 D01 切片的两张复查票），追加批次
`RV-20261210-D01` 与新发布 `R4 = REL-20261210-RECHECK-D01`
（业务截止仍为 2026-12-02 12:00，证据截止 2026-12-10 09:30），
**只物化 R4 的快照**，并逐版比对 R1/R2/R3 的 `release_snapshot_digest`：

```sh
.venv/bin/python workorder_diagnostic/bin/local_recheck.py
# 输出 all_old_unchanged: true；报告写入 workorder_diagnostic/data/recheck_report.json
```

该命令幂等（重复执行会先清除同批次 R4 产物再重建）。`verify_probe.py` 的 C14
在数据库的**临时副本**上执行同一复查流程，断言 R1/R2/R3 摘要前后完全一致、R4 中 A
仍为 180 分钟在途、复查票全部属于 D01；pytest 的
`test_recheck_only_appends_new_release` 还断言重复执行不产生重复行。
任何重建都从 CSV 确定性生成（`test_build_is_deterministic` 逐表逻辑比对两次构建完全相同），
因此“其它时间段旧版”（尤其 R3）不会被局部复查或重建改变口径。

## 部门作用域与分片

除主库外，构建器按部门生成独立分片 `data/shards/dept_d01.db`、`dept_d02.db`、
`dept_d03.db`（同样含全部发布定义、视图与索引，快照只含本部门）。可单独打开：

```sh
.venv/bin/datasette serve workorder_diagnostic/data/shards/dept_d02.db --port 8002
```

C13 断言：D01 分片含 A 而 D02 分片不含 A、D02 分片没有任何 D01 票；
A 的点查计划为 `SEARCH snap_order_state USING PRIMARY KEY (release_id=? AND order_id=?)`
（`query_order.py` 会打印计划）。诊断查询全部以 `release_id + order_id/department_id`
为主键/索引前缀，不需要扫描无关部门的整卷历史。

## 文件清单

```
workorder_diagnostic/
  README.md                     本文件（启动与验收指南）
  metadata.json                 Datasette 元数据 + 11 个罐头查询
  datasette_plugin/workorder_board.py  /workorder 诊断台与 /workorder/api，启动时注册罐头查询
  diag/core.py                  建库、双截止快照引擎、视图、摘要、构建/复查
  diag/acceptance.py            15 项验收检查与单工单追溯
  bin/build_diagnostic.py       幂等构建主库 + 分片 + build_report.json
  bin/verify_probe.py           独立验收探针（退出码即结果）
  bin/local_recheck.py          D01 局部复查 -> 追加 R4（旧版不变）
  bin/query_order.py            单工单跨版本票证追溯 + 查询计划
  bin/serve.sh                  Datasette 启动包装
  data/source/*.csv             权威源数据（部门/工单/承诺/段/发布/接收表/状态表/票台账）
  data/review/recheck_d01_20261210.csv  局部复查追加票（D01）
  data/workorder_diagnostic.db  预构建主库（15 工单 / 59 票 / 3 发布 / 10 视图）
  data/shards/dept_d0{1,2,3}.db 部门分片
  data/build_report.json        最近一次构建的行数与摘要
  tests/test_diagnostic.py      8 个 pytest（语义/数字/确定性/复查不变/分片/ASGI 端到端）
```

## 复核建议

1. 先跑 `verify_probe.py`：15/15 即覆盖题面全部明示对照（C03/C04 的 120→180、
   C06 的 B=220、C07 迟签延迟 140/1335 分钟、C08 排除段 180、C10 R3 独立、
   C11 旧面板 12 单 1965 分钟、C14 复查不变性、C13 分片隔离）。
2. 启动 `serve.sh` 打开 `/workorder`，切换 R1/R2/R3，并用页面上的票号链接核对
   `tickets` 行与 `raw_receiving/raw_status` 源表。
3. 若环境禁止绑定端口，用上面的 `datasette ... --get /workorder` 或
   `pytest workorder_diagnostic/tests/`（ASGI 直连，不监听端口）复验 Datasette 层。
4. 不要为了“让数字更好看”直接改 `snap_*` 表；口径修改应改 `data/source/*.csv`
   后重新 `build_diagnostic.py`，或通过 `local_recheck.py` 追加新发布版本。
