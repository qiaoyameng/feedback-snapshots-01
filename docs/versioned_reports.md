# 版本化发布台账（VersionedReports）

纯 Ruby 标准库实现，无第三方依赖。验证方式：

```sh
ruby spec/versioned_reports/versioned_reports_spec.rb
```

## 领域对象

- `Packet`：同一下载地址收到的一份报文，分三类
  - `:full` 全量底稿，携带全部门店行
  - `:correction` 局部更正，只携带被更正的门店，`amends_edition` 明示被更正版次
  - `:transfer` 同一请求内的跨区门店转移，同时引用两份地区基线
- `Receipt`：接收记录。每份报文（含重发）单独留痕，可用 `Ledger#open_source(seq)` 打开当次真实来源与下载地址。
- `Projection`：单个业务版本（业务日期 + 基线 + 版次）的纯计算投影。
- `Snapshot`：可对外发布的视图，含门店数值、地区合计、截点时间与接收记录。
- `Gap`：缺件描述；`Approval`：转移/更正的批准次序留痕。

## 规则与实现对应

| 题面规则 | 实现位置 |
| --- | --- |
| 更正可先到，但同版次全量未到齐不发布、只报缺口 | `Materializer#call` 无 `:full` 时 `ready?` 为 false；`Ledger#gaps` |
| v1 全量到齐即可查合计 7 | `Ledger#latest_view` 选最新就绪版次 |
| v2 全量到齐后，先到的更正（甲=9）覆盖底稿（甲=6），合计 13 | `Materializer` 以全量为底，按接收次序叠更正 |
| 同名 v2 但属另一地区基线，甲区继续等自己的底稿 | 分桶键含 `baseline`，两基线查询互不串数 |
| 重发整个 v1 不重算历史 | `@frozen_publications` 首次发布即冻结；重发只新增 `Receipt` |
| 从接收记录打开每次真实来源 | `Ledger#open_source(seq)` |
| 缺件时仍可查已确认版本和待补缺口；重开不会把非同基线的乙算成 2 或 0 | `latest_view` 只在同基线内取数，缺件返回 `:waiting` 视图 |
| 转移单引用两份基线，只到齐一边可看原两份报表但不能先减后加 | `confirm_transfer` 缺边抛 `TransferPending`；转移在视图组装层统一套用，不改底稿投影 |
| 转移原子性 | `Materializer.apply_moves!` 先整单校验再统一落账；`Ledger#validate_moves!` 归属不符整单作废 |
| 同业务日期、明示不同版次的单独更正，按批准次序可查 | `Ledger#confirm_correction` 与 `#approvals`（含前后地区截点） |
| 月卷其余地区已结账，合并只读两个地区 | `ScopedReader` 限定基线/地区，越界读取抛 `ScopeViolation`，批准记录留存实际 `AccessScope` |

## 关键取舍

- 转移不回写各基线的底稿投影，而由 `Ledger` 维护按业务日期隔离的转移状态层，
  在组装视图时统一处理迁出/迁入，避免任何"先减后加"的中间态。
- 历史发布视图冻结存档；当前查询始终从最新就绪版次重新投影并叠加已批准的转移、更正，
  两者互不污染。
