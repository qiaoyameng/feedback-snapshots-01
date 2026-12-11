# GSB1109-PERSONAL-63112 — 仓位分配消息换代迁移

本目录在 Kombu 基线仓库中新增了一个**零第三方依赖**的 Python 包
`position_migration`，把题面描述的两代仓位消息迁移规则实现为可运行、可查询、
可持久化的双订阅分配台账，并附带逐条对应题面条款的 pytest 规格测试与端到端
演示脚本。

## 运行验证

```sh
# 33 个 pytest 用例（含 1 个调用完整剧情的主测试）
.venv/bin/python -m pytest -q t/unit/test_position_migration.py

# 完整题面剧情的 37 项不变量检查（退出码 0 即全部通过）
.venv/bin/python examples/gsb1109_position_migration_demo.py \
  --state "$TMPDIR/gsb63112-state.json"

# 基线环境回归（.feedback/README.md 给定命令，另加本任务测试）
.venv/bin/python -m pytest -q \
  t/unit/test_position_migration.py \
  t/unit/test_serialization.py t/unit/test_connection.py t/unit/test_messaging.py \
  -k 'not accept__content_disallowed'
```

## 模块布局

- `position_migration/model.py` — `Position`（普通仓位 `B/4`）、`BinRange`
  （含端点的货位区间）、`ExtendedAllocation`（批准号 + 版次 + 多段范围，
  如 `E-12 v2 = B/4-6 + D/2-3`）及等价性判定。
- `position_migration/messages.py` — `Envelope` 原信封保留、正文/消息头声明抽取、
  旧正文契约兼容投影、新头格式投影、E-12 不可交付回执构造；兼容
  `warehouse`/`bin` 及常见别名、`"B/4"` 文本、Kombu 风格消息对象。
- `position_migration/subscriptions.py` — `Subscription`/`Delivery` 持久队列，
  `queued → delivered → confirmed` 签收状态、断线 `connect/disconnect`。
- `position_migration/ledger.py` — 按签发号维护的 `IssueState`、
  每张签发号唯一的 `WarehouseReceipt`（入仓回单）、`ConflictRecord`
  （冲突待核，保留两份实际声明）。
- `position_migration/store.py` — `MemoryStore` 与原子写盘的 `JsonFileStore`。
- `position_migration/gateway.py` — `MigrationGateway` 门面：摄入仲裁、
  双出口扇出、去重、冲突保留原件、签收、重启重开与全量查询。
- `position_migration/scenario.py` — `run_narrative()`，按题面顺序执行完整剧情并
  返回 37 项 `Check`。
- 根目录兼容门面：`solution.py`、`warehouse_migration.py`、
  `position_allocation.py`、`gsb1109_personal_63112.py`，均再导出完整 API。
- 测试：`t/unit/test_position_migration.py`；演示：
  `examples/gsb1109_position_migration_demo.py`。

## 题面规则到实现的对应

| 题面条款 | 实现位置 / 测试 |
| --- | --- |
| 合法旧来件按正文 `warehouse`/`bin` 归属 | `gateway._confirm_new_issue` 的 body-native 分支；`test_legal_legacy_message_attributed_by_body` |
| 只有新版头 B/4：新出口读头；旧出口兼容来件正文仍为 `warehouse=B, bin=4`，原信封不变 | `messages.project_legacy_compat_message`；`test_header_only_modern_b4_*`、`test_projection_preserves_original_envelope` |
| 正文 A/3 与头签 B/4 同号冲突：无正式仓位、两份声明可查、任一订阅无正式分配 | `gateway.receive` 的 mismatch 分支 + `ConflictRecord`；`TestConflictArbitration` |
| E-12 第 2 版范围 B 仓 4–6、D 仓 2–3，不能用普通仓位表示；两段范围版次齐全的正式出件 | `model.ExtendedAllocation`；`TestExtendedE12` 与剧情检查 16–18 |
| 旧版只收 E-12 不可交付回执 + 原件编号，普通来件照常 | `build_undeliverable_receipt` + `KIND_UNDELIVERABLE_RECEIPT`；`test_old_subscription_only_gets_undeliverable_receipt` |
| 重启后同号冲突回执继续可查 | `JsonFileStore` + `MigrationGateway.reopen`；`TestPersistenceRestart`、剧情两次重启检查 |
| 同签发号两代格式再来且仓位等价 → 一张入仓回单 | `_record_duplicate` + `allocations_equivalent`；`test_same_issue_cross_generation_equivalent_has_one_receipt` |
| 不同签发号同仓位各自投交 | `test_different_issue_numbers_same_position_deliver_separately` |
| 同号实际仓位不同：保留已确认原件，后件冲突待核 | `_record_cross_arrival_conflict`；`TestDeduplicationAndIssueKeys` |
| 断线恢复：旧订阅收到 E-12 回执与 B/4；新订阅不多收需入仓的 E-12；随后双方确认其它来件 | `TestSubscriptionSignOffAndReconnect::test_recovery_timeline_*` 与剧情检查 19–26 |
| 双方实际签收消息、原信封、签发号、已确认/待确认位置可查 | `signed_messages`、`report`/`to_json`、`allocation_for`、`pending_conflicts`；`TestQuerySurface` |
| 冲突集中到达时另一仓 C/2 正常消息可在两代确认，冲突不成为正式分配 | `test_conflict_burst_does_not_block_other_warehouse_normal` 与剧情检查 27–32 |

## 常用 API

```python
from position_migration import MigrationGateway, legacy_envelope, modern_header_envelope, extended_envelope

gw = MigrationGateway("state.json")          # 省略路径则为内存态
gw.receive(modern_header_envelope("ISSUE-1", "B", 4))
gw.new.receive()                              # 新订阅拉取（消息头契约）
gw.old.receive()                              # 旧订阅拉取（正文兼容契约）
gw.confirm("new", gw.new.deliveries[0].delivery_id)
gw.report()                                   # 订阅签收/回单/冲突/已确认与待确认位置
gw = MigrationGateway.reopen("state.json")   # 重启恢复
```

门面还提供别名 `Gateway`、`MigrationRouter`、`WarehouseMigration`、
`PositionAllocationService`、`MigrationCoordinator` 等；摄入入口另有
`ingest/handle/process_message/route/add_message` 等别名。
