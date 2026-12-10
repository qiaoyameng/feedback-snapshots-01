# Reconciliation 对账子系统

本目录实现“收货 CSV 短标题跨模板换版”的对账规则。它独立于 CSV gem 的
解析器，只复用标准库 `CSV` 读取源表，全部领域代码位于 `lib/reconciliation`，
测试位于 `test/reconciliation`。

## 业务规则

### 入账（Ledger）

1. 解释依据是登记的供方、源表签发日期和正式模板版本：
   - `TemplateRegistry#version_for` 选取签发日当天生效的最新登记版本；
   - 同一显示标题在旧模板可表示净量（`:net_quantity`），在新模板表示
     总量（`:gross_quantity`），另一供方则始终登记为总量。
2. 换版当天补收前天签发的旧表：补收只追加新流水，期间由源表自己的
   签发日期推导（指向前天所在期间），不会改写既有流水。
3. 封存快照（`Ledger#seal`）不可变；后续补收后用 `Ledger#reopen` 复开
   的仍是封存时的流水，可用 `Snapshot.diff` 在早晚两个截点间对账。
4. 显示归一后撞名的列只有批准的原列能入正式账；冲突列入待核，并记录
   来源列坐标和待核原因。原标题（含带引号形式）与原始值始终保留。
5. 两类待核状态：
   - `template_registration_missing`：供方模板登记缺失或签发日无生效版本；
   - `issue_date_missing`：源表缺少签发日期。
   另有 `heading_collision` 与 `heading_not_interpreted` 两类列级待核。

### 投递签（DeliveryManifest）

1. 一张共用投递签覆盖同一供方的多页来件，候选解释版本限三种
   （`MAX_CANDIDATES = 3`），且候选必须属于该供方。
2. 每张源表先用自身实际列、签发日期和带引号的原标题逐列核对，
   结果保留在 `PageResult#column_checks`（坐标、原标题、归一显示名、
   每个候选版本的 `:approved` 或具体阻断原因）。
3. 只有对每一页都批准的共同版本才能整批发布；两页各自可交但批准版本
   不交叉时，两页保持可查，整批不发布（`published?` 为假，且不产生
   已发布分区，`record` 可把拒绝决定留档为旧汇总）。
4. 次日补签（`amend`）只重建被改页的分区和版次；未改页沿用旧决定里
   各自的批准版本。会计分区（`AccountingPartition`）封存后拒绝任何
   写入，并且拒绝其他供方同名列的顶替（`SupplierMismatch`）。
5. 每次决定的 `summary` 都给出实际选择的版本、受影响流水数量、
   原表坐标与版次，可从早晚两个截点对账。

## 目录结构

- `lib/reconciliation/heading.rb`：原标题保留与显示归一。
- `lib/reconciliation/template_version.rb`、`template_registry.rb`：
  模板版本（含生效窗口）与按供方/签发日选版。
- `lib/reconciliation/source_table.rb`：源表、原列、单元格坐标与撞名检测。
- `lib/reconciliation/ledger_entry.rb`、`ledger.rb`、`snapshot.rb`：
  流水、待核原因、封存快照与截点差异。
- `lib/reconciliation/delivery/`：投递签、逐页核对、会计分区与补签历史。
- `test/reconciliation/`：场景夹具与测试；`mini_testcase.rb` 是无网络
  环境下的轻量断言框架（仓库环境无法安装 test-unit/minitest）。

## 运行

```sh
ruby run-reconciliation-test.rb
```
