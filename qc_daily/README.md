# 质检日报 · 真实 Huey 双出口验收场景（GSB1109-PERSONAL-63124）

本包在 **Huey 3.5.4**（仓库自带源码 + `.venv` 可编辑安装）上，用真实的
SqliteHuey 任务执行与结果库，复现并锁定题目中的质检日报台账/版本/追溯规则。
所有数字都来自 Huey 任务结果，回执号即 Huey task id，可跨进程按回执读回。

## 一键运行

在仓库根目录（`workspace/`）执行：

```sh
.venv/bin/python -m qc_daily.cli run        # 从零重建 runtime/ 与 exports/，末尾自动验收
.venv/bin/python -m qc_daily.cli verify     # 对已交付物跑 25 项检查（退出码 0/1）
.venv/bin/python -m pytest -q -o addopts= qc_daily/tests
```

也可以用根目录便捷脚本：

```sh
.venv/bin/python qc_daily_demo.py run
.venv/bin/python qc_daily_demo.py receipt QC-TRIAL-K-OLD-20261212-02
```

## 按回执查试算与正式

```sh
# 旧组 K 转移前同覆盖、日报真正采用的第 2 份历史试算（结果 8）
.venv/bin/python -m qc_daily.cli receipt QC-TRIAL-K-OLD-20261212-02
# 旧组 K 同覆盖第 1 份历史试算（同样 8，独立回执）
.venv/bin/python -m qc_daily.cli receipt QC-TRIAL-K-OLD-20261212-01
# 批号 H 给新组的跨范围试算（结果 5，禁止并入 K 差额/计数）
.venv/bin/python -m qc_daily.cli receipt QC-TRIAL-H-NEW-20261212-01
# 已发旧日结 v1（旧归属：OLD R1=2、R2=5，合计 7）
.venv/bin/python -m qc_daily.cli receipt QC-OFFICIAL-DAILY-20261212-V1
# 转移后下一版 v2（OLD=5、NEW=2，合计 7）
.venv/bin/python -m qc_daily.cli receipt QC-OFFICIAL-DAILY-20261212-V2
# 交班来件首次投递 / 晚到重投（applied / duplicate）
.venv/bin/python -m qc_daily.cli receipt QC-INTAKE-SHIFT-20261212-01
.venv/bin/python -m qc_daily.cli receipt QC-INTAKE-SHIFT-20261212-01-REDUP
```

回执结果保存在持久化 SQLite：`qc_daily/runtime/quality_huey.db`
（Huey `kv` 表，键为回执号；读取一律 `peek`，非破坏性，可反复重读）。
全部 14 张回执的清单与读回哈希见 `qc_daily/exports/receipt_index.json`。

## 两个可独立读回的出口

- 试算出口：`qc_daily/exports/trial/trial_export_20261212.json`（同内容 `.md`）
  - 历史同范围比较：K/OLD 的 R1+R2 试算 8（两份历史回执）对 v1 正式 7，差额 **+1**
    （分行 R1 +1、R2 0），状态 `locked_historical_comparison`，可重读。
  - 当前差额格：转移后 `OLD/K/R2`（正式 5）与 `NEW/K/R1`（正式 2）都没有同范围
    可比试算，两格均为 `difference_pending_verification`（差额待核，差额留空）。
  - 跨范围排除：`H/NEW` 试算 5 单列于 `out_of_scope_trials`，标记不得进入
    `current_difference` 与 `official_count`。
- 正式出口：
  - `qc_daily/exports/official/official_daily_20261212_v1.json`（+ `.md`）：
    已发旧日结，旧归属 `OLD: R1=2, R2=5 = 7`，`issued_locked`，文件 sha256 记录在
    `runtime/state.json`，后续版本不改写它。
  - `qc_daily/exports/official/official_daily_20261212_v2.json`（+ `.md`）：
    接收组正式切换后发布，单文档内两个归属同时有效：`OLD=5（仅 R2）`、
    `NEW=2（K/R1）`，总计仍为 7；Huey 任务内置转移票约束校验（R1 恰好移动 2、
    R2 保持不变）。
- 可追溯日报：`qc_daily/exports/daily_report_20261212.json`（+ `.md`），
  Huey 装配回执 `QC-REPORT-DAILY-20261212-V2`，追溯链包含：
  - 真正采用的试算回执 `QC-TRIAL-K-OLD-20261212-02`、任务名、结果与输入单
    `inputs/trial_K_OLD_full_sheet_02.json` 的 sha256；
  - 全部输入台账（2 条确认事实 + 3 张试算单）的文件与哈希；
  - 转移票 `XFER-K-R1-20261212-01`、交班单 `SHIFT-20261212-01`、
    正式切换 `SWITCH-NEW-20261212-01` 的 Huey 回执与文档哈希；
  - 来件 `IN-20261212-SHIFT-001` 的两次投递回执与 applied/duplicate 结果。

## 关键时间线与版本可见性

固定业务时钟（`qc_daily/core.py`）驱动，证据落盘在 `qc_daily/runtime/`：

1. `08:30` 登记 K/OLD 确认事实 R1=2、R2=5（Huey 回执）。
2. `09:00–09:10` 三份历史试算经 Huey 执行：K/OLD 两份 8、H/NEW 一份 5。
3. `10:00` 发布旧日结 **v1** 并锁定。
4. `14:00` 转移票确认仅指 K/R1=2、排除 R2；`14:20` 交班单移转 2 件。
5. `14:20:05` 来件首次投递（applied）；`14:21:30` 晚到重投（同 `dedup_key`，
   Huey KV `put_if_empty` 去重 → duplicate，转移只落地一次）。
6. `14:25` 旧组已撤出 2 件、新组尚未正式切换时读取“现版”，留痕于
   `runtime/reads/current_before_switch.json`：指针仍是 v1，文档是完整原日报
   （OLD R1=2、R2=5，合计 7）。
7. `14:27` 转移后按旧组查试算，留痕于
   `runtime/reads/old_group_trial_after_withdrawal.json`：Huey 仍返回此前版次 8。
8. `15:30` 接收组通过正式切换；`15:40` 发布 v2；`15:45` 试算出口；`15:50` 日报。
9. 全部回执用**全新 Huey 实例** peek 读回并校验结果哈希，写 `receipt_index.json`。

事件流水见 `runtime/events.jsonl`，版本指针/幂等键见 `runtime/state.json`，
不可变输入凭据见 `runtime/inputs/`。

## 代码结构

- `core.py`：固定回执号、业务常量、哈希/JSON 工具、`make_huey`、`read_receipt`。
- `tasks.py`：8 类真实 Huey 任务（事实登记、试算计算、凭据登记、幂等来件、
  切换记录、正式出口、试算出口、日报装配）与业务校验。
- `documents.py`：生成带哈希的输入文档（事实/试算单/转移票/交班单/切换/来件）。
- `scenario.py`：时间线编排；用与 `huey.consumer.Worker` 相同的
  `dequeue() -> execute()` 循环确定性排空队列，并落盘全部交付物。
- `verify.py`：25 项验收检查（CLI 与 pytest 共用）。
- `render.py`：出口/日报的 Markdown 渲染。
- `cli.py`：`run / receipt / trial / official / report / verify / consumer`。
- `tests/test_qc_daily.py`：端到端测试，含跨进程 CLI 回执读回与真实
  Huey Worker 线程执行任务的测试。

## 用真实消费者进程执行（可选）

演示与测试使用与消费者完全相同的 Worker 执行路径；也可以启动独立消费者：

```sh
.venv/bin/huey_consumer qc_daily.huey_app.huey -w 1
# 或
.venv/bin/python -m qc_daily.cli consumer
```

`qc_daily/huey_app.py` 暴露模块级 `huey = SqliteHuey(...)` 与全部已注册任务，
消费者加载后即可从同一 SQLite 队列与结果库工作。
