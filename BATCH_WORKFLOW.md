# 版本化批次归档 / 质检 / 发布工作流

用 `aiosqlite` 实现题面要求的批次版本控制：明细先落本地库，质检核对总量与批头；
明细补正生成不可变新版本；迟到的旧版质检通过只能留查，不能授权切版；发布始终读取
同一版本的批头与可见明细；不同批次各自独立前进；重启后两次读取仍可查到历史 v1、
正式 v2 与中途待核记录。

## 运行

```sh
# 一键运行完整 A/B 场景：时间线 + 派生全新进程做重启后两轮读取校验
.venv/bin/python run_batch_scenario.py

# 指定数据库文件（重复运行会重建该演示库）
.venv/bin/python run_batch_scenario.py --db /tmp/batch-63086.db

# 只对已有数据库做重启后双读校验
.venv/bin/python -m batch_workflow verify --db /tmp/batch-63086.db --rounds 2

# 运行全部验收测试（stdlib unittest，无需 pytest）
.venv/bin/python -m unittest discover -s tests -v
```

退出码 `0` 表示场景与全部不变量校验通过；`verify` 发现任何不一致时退出码为 `1`。

## 场景与题面数据的对应

| 题面事实 | 库内记录 |
| --- | --- |
| 批 A v1 明细 3、4，质检拿到 7 | `R-A-1` / `A-H1`(总量 7) / `A-D1` 指纹 `d22d48e9…`，`detail_rows` 为 3、4；`QC-A-V1` 实际读取并记录 `observed_total=7`，结果 `QR-QC-A-V1 passed=1` |
| 补正第二行 4→5，形成 v2 | 新接收 `R-A-2(kind=correction)`、新批头 `A-H2`(总量 8)、新明细版本 `A-D2` 指纹 `c3970168…`，行 3、5；`A-D1` 原行原样保留 |
| v1 通过先回来，不得发布 A-v2 | `publish_version("A", detail_version_id="A-D2", qc_run_id="QC-A-V1")` 抛 `VersionAuthorizationError`；`QC-A-V1`/`QR-QC-A-V1` 仍保留为历史 |
| 批 B 完成质检可先出 | `B-D1`[10,20]、`B-H1`=30、`QC-B-V1` 通过；`P-B-V1` 先于 `P-A-V2` 写入（`workflow_events` 事件号可证顺序），`batch_current.B=P-B-V1` |
| v2 按 8 对平后才能切换 | `QC-A-V2` 真实读 `[3,5]` 得 8，指纹与 `A-D2` 一致、与 `A-H2` 总量对平，`QR-QC-A-V2 passed=1` 后才允许 `P-A-V2`，`batch_current.A=P-A-V2` |
| 重启后读两次结果 | `python -m batch_workflow verify` 在新进程中打开 SQLite 文件，每轮新建 aiosqlite 连接，两轮快照 JSON 完全一致 |
| 历史 v1、正式 v2、中途待核均可查询 | `history_for_batch("A")` 返回两个版本的接收/批头/明细/质检/发布；`workflow_events` 永久保留 `QC-A-V2` 的 `qc_dispatched(status=pending)` 等变迁事件，`midway_pending_trail("A")` 可查 |

演示输出中的关键标记：`已拦截切版`、`[历史 v1]`、`[正式 v2]`、`[中途待核]`、
`[独立批次 B]`、`[顺序留痕]`、`两次独立读取结果完全一致`、
`全部重启后读取校验通过`。

## 数据模型（实际 aiosqlite 记录）

所有写入都经过单个 aiosqlite 连接（后台线程 + asyncio），多语句变更使用显式
`BEGIN IMMEDIATE` / `COMMIT` 事务，连接以 `isolation_level=None` 打开并开启
`PRAGMA foreign_keys=ON`。

- `receipts`：接收记录。每次接收（初次 `initial` / 补正 `correction`）一行，
  关联当时的批头版本与明细版本，保留“接收的版本”。
- `batch_header_versions`：不可变批头版本（`A-H1` 总量 7、`A-H2` 总量 8）。
- `detail_versions` + `detail_rows`：不可变明细版本集合。版本含
  `fingerprint`（对可见行按行号规范化后的 SHA-256）、`row_count`、`total_amount`；
  补正只新增版本，绝不就地改旧行。`detail_rows.visible=0` 的作废行留查但不进入
  指纹、质检读取与发布可见集。
- `qc_runs`：质检输入与执行记录。派发时绑定 `detail_version_id`、
  `header_version_id`、`input_fingerprint`、`input_total`；质检 worker 真正读库后
  回填 `read_fingerprint`、`observed_total`、`fingerprint_match`、`total_match`，
  状态走 `pending → running → passed/failed`。
- `qc_results`：不可变质检结果，记录“真实读过的集合指纹”和观测总量。旧版结果
  永久可查，但授权校验按版本 id + 指纹严格匹配。
- `publications` + `batch_current`：发布（切版）记录与每批当前指针。一条发布同时
  引用同一版的批头、明细、质检 run 与 result 指纹；每批独立维护当前指针，
  发布 A 不会影响 B。
- `daily_report_entries`：日报快照，按 `(日期, 批次, 版本号)` 逐版本标注质检
  状态；某版本只有绑定自身指纹的通过结果才记 `passed`，杜绝“旧版通过把新版标通过”。
- `workflow_events`：追加式事件流，记录接收、质检派发（含 pending 待核）、
  质检读取、结果交付、发布/复用等全部变迁及 JSON 载荷，重启后仍可查询中途状态。

## 核心规则与代码位置

- 明细先写库、版本不可变与指纹：`batch_workflow/store.py` 中
  `compute_fingerprint` 与 `BatchWorkflowStore.record_receipt`。
- 质检指向真实读过的集合：`BatchWorkflowStore.dispatch_qc` /
  `read_qc_input` / `deliver_qc_result`。
- 旧结果不能授权切版（关键拦截）：`BatchWorkflowStore.publish_version` 内的
  `run["detail_version_id"] != detail["detail_version_id"]` 与结果指纹比对，
  抛 `batch_workflow/errors.py` 的 `VersionAuthorizationError`。
- 发布读取同一版批头与可见明细：`BatchWorkflowStore.read_published` 在单个读事务内
  组装 publication → header → detail → visible lines → qc 记录；发布前还会在同一
  写事务内重读并复核指纹与合计。
- 批次独立前进：`batch_current` 以 `batch_id` 为主键，发布只更新本批。
- 日报不串版：`BatchWorkflowStore.build_daily_report` 只承认
  `qc_results.detail_fingerprint == detail_versions.fingerprint` 的通过。
- 题面时间线与重启双读校验：`batch_workflow/scenario.py` 的 `run_timeline` 与
  `verify_after_restart`；CLI 见 `batch_workflow/__main__.py`，根入口
  `run_batch_scenario.py`。
- 验收测试：`tests/test_batch_workflow.py`（9 个用例，含真实子进程跑
  `run_batch_scenario.py` 与 `verify` 的重启验证）。

## 作为库使用

```python
import asyncio
from batch_workflow import DetailLineInput, open_store

async def main():
    async with open_store("batch.db") as store:
        receipt = await store.record_receipt(
            "A",
            [DetailLineInput(1, 3), DetailLineInput(2, 4)],
            declared_total=7,
        )
        qc = await store.dispatch_qc("A", detail_version_id=receipt["detail_version_id"])
        await store.run_qc(qc["qc_run_id"])
        await store.publish_version("A", qc_run_id=qc["qc_run_id"])
        snapshot = await store.read_published("A")
        print(snapshot["batch_header"]["declared_total"],
              [row["amount"] for row in snapshot["visible_lines"]])

asyncio.run(main())
```

## 设计取舍

- 不修改 `aiosqlite/` 库源码：它是本任务使用的持久化驱动（可编辑安装于 `.venv`），
  业务实现全部位于新增的 `batch_workflow/` 包与 `tests/`。
- 质检的异步在场景中用确定性的“派发 → 真实读取 → 延迟交付结果”两阶段表达，
  不依赖 `sleep` 或并发时序，因此同一脚本可重复、可测试地复现“旧结果先回来”。
- “中途待核”同时以两种方式保留：`qc_runs` 的完整生命周期时间戳，以及追加式
  `workflow_events` 中 `qc_dispatched(status=pending)` 事件；即使任务后来完成，
  重启后仍能查询到待核时刻的记录。
