# 订阅成品与订单事件账本

`databases.subscriptions` 在 `Database` 之上实现一个 append-only 订单事件账本，
以及两张可查询的订阅成品（按业务日期、按线路）。所有示例使用 SQLite，
换成 PostgreSQL/MySQL 时代码不变。

## 表结构

- `order_events`：不可变事件流，`event_id` 唯一，按 `seq` 排序。
- `order_positions`：按业务日期从事件流折叠出的每单当前状态，
  同时保留第一次有效事件的 `original_route` / `original_quantity`。
- `daily_totals`：按日成品，每个业务日期一行当前版本。
- `route_totals`：按线路成品，每个 `(业务日期, 线路)` 一行当前版本；
  曾经出现过、当前归零的线路保留显式 0 行。
- `projection_versions`：每次发布的版本快照（含 `reason` 与 `confirmed`），
  支撑更正前、更正后、撤回后的报告查询。

## 业务保证

### 改签折叠，不重不漏

刷新是「按日期整体替换」而不是增量累加：先重新折叠事件流，
再整体重建当日两张成品。因此晚到的改签会把 E 从东线撤下、以 5 件落到西线，
重复刷新或重复投递都不会让西线累加两次，东线也不会残留旧 E。

3 日改签后：日成品为 2 个事件、11 件；东线 0 件，西线 11 件。

### 幂等事件

`OrderLedger.append` 以 `event_id` 去重，重复投递返回 `False` 且不写入。
重复改签无法复活已撤回的 F，也无法让 E 重新进入东线。

### 旧接口视图

`OrderLedger.original_route_view(date, route)` 返回
`(business_date, route, order_ref, quantity)`，按订单**第一次有效线路**定位。
E 改签后仍可在东线查到 `E = 4`。

### 版本报告

`SubscriptionProducts.history(...)` 返回每个成品发布过的全部版本。
3 日日成品依次为 10（初始）、11（改签后）、5（撤回 F 后），
三个已发版本都可追溯。

### 按日隔离

刷新与恢复都以业务日期为参数，只重建当日数据；
其他日期已经出件的 2 件不会被重发，版本历史也不增加。

### 故障恢复

两张成品分两个事务发布：日成品先提交（立即可读），
线路成品随后确认。`refresh(..., confirm=False)` 可模拟
「一张已可重读、另一张尚未确认」的故障。

恢复时 `confirm_pending` 只重做未确认的成品，已确认的成品版本号不变，
所以恢复后两张现版相互一致，且各自只有一次有效更新；
被废弃的未确认快照仍保留在历史中并标记 `confirmed = 0`。

## 用法

```python
from databases import Database
from databases.subscriptions import SubscriptionService

database = Database("sqlite+aiosqlite:///orders.db")
await database.connect()
service = SubscriptionService(database)
await service.create_all()

await service.place("2026-12-03", "E", "east", 4)
await service.place("2026-12-03", "F", "west", 6)
await service.refresh("2026-12-03", reason="initial")

await service.change("2026-12-03", "E", "west", 5)
await service.refresh("2026-12-03", reason="change")

await service.withdraw("2026-12-03", "F")
await service.refresh("2026-12-03", reason="withdraw")

# 现版查询
await service.products.daily("2026-12-03")
await service.products.route("2026-12-03", "west")

# 旧视图与版本报告
await service.ledger.original_route_view("2026-12-03", "east")
await service.products.history("daily", "2026-12-03")

# 故障恢复与一致性校验
await service.recover("2026-12-03")
await service.verify("2026-12-03")
```
