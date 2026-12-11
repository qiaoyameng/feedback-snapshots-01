# 交班日报入口切换方案

## 要解决的问题

旧库中每份已发报告都带有“当时覆盖了整班”的证明。新库同名视图里早班、晚班都能
查询，但：

- 晚班只有试算（TRIAL），不是正式内容；
- 早班上午的完整回单只证明早班一个班，不能外推到晚班；
- 上一次仅以“视图能打开”为判据就切换，导致晚班报表流出预估内容。

结论：**“视图能打开”不是切换判据，逐班的整班覆盖回执才是。**

## 核心规则

1. 路由按班独立判定，不做整库一刀切。某班在 `shift_read_grants` 中有完整授权，
   读口才指向新版视图 `daily_report_v2`；否则一律读旧正式视图 `daily_report_v1`。
2. 授权的前置条件是班签准（APPROVED）：逐笔数据全部落在班次窗口内，且实际数据
   窗口与班次窗口完全一致，据此签发 `CoverageReceipt`。任何一笔窗口外数据都拒签。
3. 发布在**单个数据库事务**内完成：复核签准状态 → 复核窗口外数据为零 → 复核覆盖
   回执存在且完整 → 写授权 → 状态翻转为 PUBLISHED。任一步失败整体回滚。
4. 读口返回前再次自检：报告必须是 PUBLISHED、覆盖回执必须证明整班、逐笔数据不得
   含窗口外记录。任一不满足抛 `ReadPortIntegrityError`，因此同一班只能读到
   完整旧版或完整新版，试算内容永远无法从正式读口流出。
5. 所有状态（试算、签准、回执、授权）都持久化在业务表中，服务不持有内存开关，
   进程重启后状态原样恢复，试算数据与授权不会被误清。

## 切换流程

```
probe_view（逐班探测：openable ≠ readable，必须有整班覆盖回执）
        │
        ▼
approve_shift（班签准：窗口外为零 + 实际窗口==班次窗口 → 覆盖回执）
        │
        ▼
publish_shift（事务内复核 + 写授权 + 翻转 PUBLISHED，失败整体回滚）
        │
        ▼
read_shift（按班路由：有授权读新版，否则读旧版；返回前完整性自检）
```

- 早班签准发布后：早班读新版，晚班继续读旧版。
- 晚班确认时若新版仍有一笔窗口外数据：签准或发布被拒，授权不产生，继续读旧版。
- 发布中途失败（如授权表写入异常）：事务回滚，不留半成品；旧读口持续提供两班
  已发版本。
- 两班数据与正式覆盖都合格：两班授权落库，读口实际切换到新版，重启后保持。

## 数据表

| 表 | 作用 |
| --- | --- |
| `shift_report_versions` | 视图 × 日期 × 班 × 版本的报告及状态（TRIAL/APPROVED/PUBLISHED） |
| `shift_report_events` | 逐笔业务数据与事件时间，窗口外校验的事实来源 |
| `shift_coverage_receipts` | 整班覆盖回执（期望窗口、实际窗口、行数、窗口外行数） |
| `shift_read_grants` | 正式读口授权，读口路由的唯一依据 |

## 验收用例

`tests/shift_handover/test_cutover.py`（共 7 个，全部基于真实 SQLite 持久化和
真实逐班查询，无 mock 业务路径）：

1. `test_openable_view_with_trial_only_is_not_a_readable_port`
   复现旧误判：两班都能打开但只有试算时，探测判定不可读，读口仍返回两班旧正式版。
2. `test_morning_cutover_publishes_new_while_evening_keeps_old`
   早班签准发布后读新版（带回执与逐笔数据），晚班继续读完整旧版。
3. `test_one_out_of_window_row_blocks_evening_approval_and_publish`
   一笔窗口外数据同时拦住签准和发布时复核，晚班不产生授权、继续读旧版。
4. `test_failed_publish_rolls_back_and_old_port_survives_restart`
   授权写入失败时事务回滚：无授权、状态停在 APPROVED、试算保留；重启后旧读口
   两班已发版本与全部状态均完好。
5. `test_qualified_both_shifts_actually_cut_over_and_survive_restart`
   两班都合格时授权实际落库、读口真实切到新版，重启后仍稳定。
6. `test_read_port_rejects_version_without_full_coverage_receipt`
   覆盖回执缺失时读口拒绝输出不完整版本，同班另一班不受影响。
7. `test_old_published_reports_carry_full_shift_proofs`
   旧正式视图两班已发版本均带整班覆盖证明。

运行：

```sh
.venv/bin/python -m pytest -q -o addopts= tests/shift_handover/test_cutover.py
```
