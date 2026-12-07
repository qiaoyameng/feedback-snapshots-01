# 封存件追账：渠道日批应收/取消对账（Peewee）

本题在 Peewee 仓库内新增一套独立的日批对账实现，用 Peewee ORM + SQLite 演示
“按封存件追到账”的完整语义。不修改 `peewee.py` 与上游测试。

## 运行验证

```sh
# 1) 验收测试（13 项，含题面全部关键不变量与互换/重放）
.venv/bin/python -m pytest -q -o addopts= tests/test_order_seal_reconcile.py

# 2) 端到端剧情自检（14 项检查，打印每条 PASS/FAIL）
.venv/bin/python order_seal_scenario.py

# 3) CLI 入口（可把结果落到本地 SQLite 供人工核查）
.venv/bin/python order_seal_cli.py --db /tmp/order_seal_verify.db
sqlite3 /tmp/order_seal_verify.db \
  "SELECT channel_code,visible_batch_no FROM oseal_channel_batch_state;"
```

环境基线（`.feedback/README.md` 指定）仍通过：

```sh
.venv/bin/python -m pytest -q -o addopts= tests/test_utils.py
```

## 文件

- `order_seal.py`：领域模型与服务 `OrderSealLedger`。所有表名以 `oseal_` 前缀，
  建在调用方传入的 Peewee `Database` 上（默认 `:memory:`），不依赖外部服务。
- `order_seal_scenario.py`：题面剧情的可执行脚本化驱动（甲/乙、两波到货、
  人工补录 3、行 2 收货+取消、互换顺序、重放旧清单），并提供 `run_all_checks()`。
- `order_seal_cli.py`：普通命令行入口，委托 `order_seal_scenario.main()`。
- `tests/test_order_seal_reconcile.py`：逐项验收测试。

## 题面要求 -> 实现位置

- 日批从暂存表批插：`receive_batch_wave()` 用 `StagingLine.insert_many()`
  批写暂存表；对账时 `staging_scope_select()` 用 Peewee 查询选取真实范围，
  再由 `reconcile()` 投影到 `AccountLine` / `AccountVersion`。
- 每天每渠道应收行号清单（含取消行号）：`ManifestItem.line_type` 取
  `receivable` / `cancellation`；清单按 `(channel, day, line_no)` 幂等 upsert。
- 取消证据：`receive_cancellation_receipt()`（取消回单 `CancellationReceipt`）；
  实收到货：`receive_goods_receipt()`（`GoodsReceipt`）。行 2 同时保留两类证据，
  版本轨迹为 `posted/batch v1 -> canceled/batch v2`。
- 封存件：每份到账资料先写 `EvidenceSeal`（规范化 JSON + sha256，不可变，
  `seal_key` 为确定性事件键）；`trace_line()` 把行号从证据封存件追到账行版本。
- 人工补录/普通单条入口：`create_single_entry()` 即保留的单条入口；
  `confirmed=True` 的补录是人工事实，批输入永不覆盖。行 3 与批输入
  `amount 300 vs 350`、文案差异写入 `DiscrepancyRecord`（含双方 seal 引用与
  字段级 diff），人工账行保持 v1。
- 迟到数据修正未封存账单：封批前同一行的新批输入产生 staging version 并驱动
  账行新版本；封批（`BatchRelease`）后再到的差异数据不改动已发布版本，
  转入 `LateCorrection` 隔离留证（见 `test_late_correction_before_seal...`）。
- 渠道批号推进闸门：`completion_status()` 用 Peewee 查询判定当前批范围
  `BatchScopeLine` 的每行都有清单、取消行有取消回单、且已有对账判定；
  `advance_if_complete()` 满足后才写 `BatchRelease`（发布范围快照）并把
  `ChannelBatchState.visible_batch_no` 从 1 推进到 2。甲未收齐时乙可独立
  收齐并推进（测试覆盖检查点）。
- 互换与重放一致性：对账是“全量证据 -> 权威账态”的收敛投影，快照
  `result_snapshot()` 只比较最终结果（发布范围、确认补录、当前实际版本、
  处置、差异、封存集合）。`test_swap_cancel_and_batch_then_replay_yield_identical_results`
  断言正序/取消与批插互换/重放旧清单三种运行的快照与表计数完全一致。

## 题面剧情的最终账态（ canonical 运行）

```
渠道甲 A 2026-12-08  visible_batch_no = 2  release: A:2026-12-08:1
  line 1  batch   posted   v1  amount=100      （第一波）
  line 2  batch   canceled v2                 （实收到货 + 取消回单）
  line 3  manual  posted   v1  amount=300      （人工确认事实；批输入 350 的差异已归档）
渠道乙 B 2026-12-08  visible_batch_no = 2  release: B:2026-12-08:1
  line 1/2 batch posted v1
```

甲最终实际应入（`effective_receivable_lines`，`status=posted`）只有行 1 与
人工行 3；行 2 以 `canceled` 判定留痕，不进入应收。
