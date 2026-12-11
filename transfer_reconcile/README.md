# 调拨单目的仓修复（Tortoise ORM 可运行方案）

事件溯源（event sourcing）实现：入库只追加不可变事件，当前账与报表全部由事件
按业务序号重放得到。这样「漏写列不覆盖存量」「重发只生效一次」「晚到旧件归位」
「时点报表不被后续材料改写」都是重放语义的自然结果，而不是靠入库时的特判。

## 运行

```sh
# 端到端场景测试（只用标准库 unittest，基线环境即可）
.venv/bin/python -m unittest transfer_reconcile.test_scenario -v

# 对已有库执行修复：从事件流重建当前账，冲掉错误的 NULL 覆盖
.venv/bin/python -m transfer_reconcile.repair --db-url sqlite://ledger.sqlite3
# 内存演示：.venv/bin/python -m transfer_reconcile.repair
```

注意 SQLite URL：相对路径是双斜杠 `sqlite://ledger.sqlite3`，绝对路径是
`sqlite:////data/ledger.sqlite3`，三斜杠加相对文件名会被解析到文件系统根目录。

## 文件

- `models.py` — `LedgerEvent`（不可变事件，`event_uid` 唯一去重）、
  `TransferRecord`（重放投影出的当前账）、`InboundReceipt`（每次回执的审计痕迹，
  含重复投递）、`ReportArchive`（冻结的时点报表）。
- `reconcile.py` — 纯函数状态机，无 DB 依赖，`project_all` 按
  `(seq, arrival_seq, id)` 重放全量事件。
- `service.py` — Tortoise 入库服务：事务内写事件、去重、投影重建、报表冻结。
- `repair.py` — 可运行修复入口。
- `test_scenario.py` — 按题述时间线编排的端到端验证。

## 业务规则到实现的对应

- 全量里 A 无目的仓列：事件记 `destination_provided=False`，投影只在字段被
  提供时才写入，旧值保留；全量也不会把 A 拉回东区（快照不改变归属区，
  只有显式调拨修订能改区）。
- B「状态未提供」：同理 `status_provided=False`，原状态保留。
- C 缺席东区完整覆盖：全量入库时额外写一条 `snapshot_coverage` 事件，
  `payload.present` 记录在场名单；重放到该事件时，归属东区且不在名单内的
  订单置 `is_active=False`，退出当前账。
- 西区完整版本仍列 A：西区快照正常投影，A 维持西区归属并标记已被快照覆盖。
- 南区无覆盖证明：没有南区 coverage 事件，D 完全不受东区全量影响。
- 新件漏写目的仓：修订事件不带该字段，目的仓与西区归属均不变。
- 清空目的仓：只有点名该单且 `can_clear_destination=True` 的修订生效；
  生效后 `destination_warehouse=NULL`、`pending_destination_review=True`、
  `counted_in_inventory=False`，即原件保留、归目的仓待核、不再计西区库存。
  未授权的清除尝试被忽略（测试含 `rogue-clear-A` 用例）。
- 回执重发：`event_uid` 唯一约束 + 入库前查重，重复件只留审计回执、
  不产生新事件，清除在全生命周期只生效一次。
- 时点报表：`freeze_report` 按 `cutoff_event_id` 重放并把内容原样写入
  `ReportArchive`；历史全量前、后各冻结一份，晚到旧件（`seq` 较小）只会
  修正当前账重放，绝不能改写已归档的两份出件。
- 修复：当前账只是缓存。旧应用把目的仓错误清成 NULL 后，
  `rebuild_projection()` 从不可变事件流重放即可恢复（见
  `test_repair_rebuilds_cleared_destination`）。
