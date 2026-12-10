# 计量累计产量重核对账系统（`meter_reconciliation`）

面向“旧计量器按设备、按班次上交累计读数，总账只收增量”的场景，在 Ruby CSV 仓库内新增的一套**零三方依赖**（仅用标准库与本仓库 `csv`）的导入、去重、重算、版本归档组件。验收脚本把题面的每一条验收口径都写成了可执行断言：`ruby run-acceptance.rb`（当前 **6 个场景、255 项断言全部通过**，记录见 `acceptance/ACCEPTANCE_REPORT.txt`）。

## 要解决的问题

- 读数下降有两种合法来源：**已单独确认的重启（计数器分段）** 与 **较晚获准的正式勘误（点名旧读数）**；两者都不是负产量，无法解释的下降进入待确认。
- 交班补票、回执丢失后的恢复重发，都会让同一真实事件重复到达；必须按“设备已签计数周期 + 真实事件号”幂等收件，杜绝重复增加。
- 增量为 0 是正常产量，必须作为一行确认明细保留；“没有事件”才是缺报。
- 迟到勘误只应重算受影响周期的后续明细；其他设备/班次已确认正文不得重读，且新批次必须是**完整快照**，不能只发修了一半的增量批。
- 凭据不全的组挂起待确认，但不阻塞其他凭据齐全的组出账。
- 已发出的批次版本不可变、可随时打开逐笔对账；最新版本反映后来获准的读数；归档中每条增量都能追到原件与待确认原因。

## 快速验证

```sh
# 1) 内置六场景验收（无需外部数据，约数秒）
ruby run-acceptance.rb
# 或
ruby acceptance/run_acceptance.rb
ruby -Ilib exe/meter-ledger acceptance

# 2) 生成一份完整示例用例并跑端到端流程
ruby -Ilib exe/meter-ledger init-demo examples/meter_ledger/case
ruby -Ilib exe/meter-ledger run --case examples/meter_ledger/case \
                                --out  examples/meter_ledger/out

# 3) 查看历史版本 / 逐笔差异 / 归档（基于写出的 ledger_snapshot.json）
ruby -Ilib exe/meter-ledger versions --store examples/meter_ledger/out/ledger_snapshot.json
ruby -Ilib exe/meter-ledger diff     --store examples/meter_ledger/out/ledger_snapshot.json \
                                     --from B0001 --to B0002
ruby -Ilib exe/meter-ledger archive  --store examples/meter_ledger/out/ledger_snapshot.json \
                                     --version B0001 --out /tmp/archive-b1
```

在 GSB  bundle 环境下同样通过：`bundle exec ruby run-acceptance.rb`（使用 `.gsb/Gemfile` 中 path 指向本仓库的 `csv`）。

## 目录与组件

- `lib/meter_reconciliation.rb`：入口，`require "meter_reconciliation"` 即可；主门面 `MeterReconciliation::Ledger`（别名 `MeterReconciliation::ProductionLedger`）。
- `lib/meter_reconciliation/model.rb`：`Event`、`WorkOrder`、`RestartRecord`、`Correction`、`IncrementLine`、`GroupResult`、`BatchVersion`、`Replacement`、`VersionDiff` 等不可变/快照值对象与版本差异构建。
- `lib/meter_reconciliation/csv_io.rb`：CSV 读取/写出；中英文表头别名、BOM 容忍、物理行号作为原件定位。
- `lib/meter_reconciliation/inbox.rb`：幂等收件箱与回执；身份键 `device_id|cycle_id|event_no`，重复投递只返回 duplicate，不新增回执。
- `lib/meter_reconciliation/engine.rb`：排序、勘误应用、重启分段、增量链计算、零产量/下降判定与分组凭据闸门。
- `lib/meter_reconciliation/batch.rb`：`VersionStore`（不可变版本、当前指针）与 `BatchBuilder`（完整批次构建、父版本行级变更标注、受影响组重算/其余组携带）、`ReplacementBuilder`。
- `lib/meter_reconciliation/ledger.rb`：CSV 装载、登记、`build_batch`、下游确认、JSON 快照持久化、归档查询。
- `lib/meter_reconciliation/report.rb`：批次/明细/差异/替换/归档/原件/回执/重读指标/下游确认/中文 `SUMMARY.md` 导出。
- `lib/meter_reconciliation/demo_fixture.rb`：验收与示例共用的确定性数据工厂（22 行终端事件、两份已确认重开结果 + 一份待确认重启、4 张工单、2 行交班补票、1 份迟到勘误、100 事件幂等集）。
- `exe/meter-ledger`：命令行；`run-acceptance.rb`：根级验收入口（与仓库原有 `run-test.rb` 风格一致）。
- `acceptance/run_acceptance.rb`：六场景 255 断言；`acceptance/ACCEPTANCE_REPORT.txt`：最近一次通过记录。
- `examples/meter_ledger/case/`：示例输入；`examples/meter_ledger/out/`：一次完整运行的全部归档产物。

## 输入契约（CSV，首行表头）

表头同时接受英文规范名与题面术语的中文别名（去空格/下划线、忽略大小写与 BOM 后匹配），例如 `event_no` 可写 `事件号/真实事件号/终端事件号`，`reading` 可写 `原读数/累计读数/表读数`。

- `devices.csv`：`device_id,device_name,confirmed`（已确认机台名册；名册非空时未知/未确认机台的组挂起 `unconfirmed_device`）。
- `work_orders.csv`：`work_order_id,device_id,cycle_id,opening_total,issued_at,confirmed,cycle_signature`。`opening_total` 即工单给该周期**首笔事件对应的起始总量**；`cycle_signature` 是设备已签计数周期的凭据。
- `restart_results.csv`（两份重开结果）：`restart_id,device_id,cycle_id,restarted_at,shift,baseline_reading,confirmed,result_ref`。`confirmed=false` 的重启不参与分段，其附近的读数下降进入待确认。
- `terminal_events.csv`（实际终端导入的事件清单）：`event_no,device_id,cycle_id,shift_date,shift,occurred_at,reading,sequence`。`(device_id, cycle_id, event_no)` 是真实事件身份；`shift` 只是采集属性，**跨班次不重置累计**。
- `handover_supplement.csv`（交班补票）：同事件表头；与已收件同身份的行被幂等去重。
- `corrections/*.csv`（正式勘误）：`correction_id,device_id,cycle_id,target_event_no,old_reading,corrected_reading,approved,approved_at,reason`。勘误必须点名**实际旧读数**（给了 `target_event_no` 则按事件号并校验旧读数；只给 `old_reading` 则按原读数精确命中）；找不到目标时构建直接失败且不发布任何批次。

布尔列接受 `true/1/yes/是/已确认/已签/approved/confirmed` 与 `false/0/no/否/未确认/待确认`。

## 核对算法（每组 = 设备 + 设备已签计数周期）

1. 事件按采集时间（再按序号/导入顺序）排序；每条事件的原件定位为 `来源文件:物理行号`。
2. 应用该组所有**已获准**勘误（按获准时间排序，支持链式），得到生效读数；被替换事件记录 `correction_id`。
3. 以**已确认**重启的时间点切分累计段：首段基线取工单 `opening_total`；每个重启段首笔基线取该重启结果的 `baseline_reading`（通常为 0），并在该行标注 `restart_id` 与 `baseline_kind=restart_reset`。
4. 段内逐笔计算 `increment = 生效读数 - 上一笔生效读数`（段首对上一段基线）：
   - `> 0` → `confirmed`；`== 0` → `zero`（正常零产量，保留明细）；
   - `< 0` 且无已确认重启/获准勘误解释 → 该行 `pending`（`unexplained_reading_drop`，附近有未确认重启时附 `unconfirmed_restart`）。
5. 组闸门：机台已确认、周期有设备签核、工单起始总量齐备、无未确认重启/未获准勘误、无挂起行 → `confirmed`，否则 `pending` 并带 `PendingIssue` 原因。**组之间互不阻塞**；批次始终包含全部组的完整行集。
6. 构建批次时先在内存生成完整 `BatchVersion` 并冻结，再由 `VersionStore#publish` 原子切换当前版本；构建中途异常不会产生新版本。勘误后的重建默认只重算受影响组（`recompute:` 显式指定），其他组从上一版快照携带为 `unchanged`，并在 `stats.reread_rows_by_group` / `reread_rows_by_shift` 记录本次正文重读行数。
7. 与父版本按稳定行键 `device|cycle|event_no` 逐笔比对，标注 `unchanged/replaced/recomputed/added/removed`；由带 `correction_id` 且读数被替换的行生成 `Replacement`（含旧/新读数与增量、以及同组其后被重算的 `followers`）。

## 归档产物（`--out` 目录）

- `batches.csv`：每个批次版本的类型、触发原因、父版本、已确认总数、确认/待确认组、替换数、应用的勘误、重读行数。
- `increments_B0001.csv` / `increments_B0002.csv`：每版**完整**增量明细（22 行示例），含班次、段号、基线来源、原读数/生效读数、增量、状态、变更标记、勘误/重启引用、原件文件行号、待确认原因。
- `diff_B0001_B0002.csv`：上一版到当前版的逐笔对账（示例中仅 H04 `replaced`、H05 `recomputed`，其余 20 行 `unchanged`）。
- `replacements_B0001_B0002.csv`：哪条事件被哪份勘误替换、旧→新读数/增量、受影响后续明细。
- `archive_increments.csv`：最新账全部增量；`archive_pending_lines.csv` 与 `archive_pending_reasons.csv`：待确认行与原因；`source_documents.csv`：事件→原件文件/行/回执映射；`receipts.csv`：实际收件回执与投递尝试次数；`import_log.csv`：每次导入行数/新收/去重；`reread_metrics.csv`：每版本每组/每班正文重读量；`downstream_confirmations.csv`：总账下游确认记录；`SUMMARY.md`：中文逐组逐笔报告；`ledger_snapshot.json`：可跨进程 `Ledger.load_json` 打开任意旧版。

## 验收口径对照（`acceptance/run_acceptance.rb`）

| 题面验收点 | 场景 | 关键断言/产物 |
| --- | --- | --- |
| 从实际终端导入的事件清单 + 两份重开结果核对 | A、F | 22 行导入；`RR-D01-01/02` 两次重启分段；D01 九笔增量 `10,15,0,15,12,18,15,8,12`、合计 105；班次小计 `25/45/23/12`；CLI 端到端出全部文件 |
| 交班补票重复增加；正常零产量被当成没报 | A | 补票 2 行全部 duplicate；唯一事件/回执各 22；E03 增量 0 状态 `zero` 且保留原件行号；若按旧逻辑重复 E04 会多计 15 |
| 百份平常事件、一处提交成功回执丢失、恢复只产生一份实际收件 | B | 100 事件各 +3、合计 300；B0047 首投已收件、回执丢失后整单恢复 100 行全 duplicate、单事件重试仅累计投递尝试；该身份回执恰 1 份、总回执 100；`receipts.csv` B0047 仅一行 |
| 迟到更正于后半段新增被下游确认后生效；核实际受影响后续明细与总数；其他设备/班次正文重读为零 | C | B0001 先由总账确认；`CR-D04-01` 点名旧读数 1040→1046；B0002 中 H04 `10→16 replaced`、H05 `10→4 recomputed`，H01–H03/H06–H08 不变；班次小计 B 20→26、C 40→34，周期总数仍 80；差异键恰为 H04/H05；B0002 重读仅 D04 8 行，D01/D02/D03 重读为 0 且行值与 B0001 完全一致 |
| 待补的一组不拦住凭据齐全的组 | A、D | D03（重启未确认+下降）`pending` 且带原因；D01/D02/D04 正常确认，B0001 已确认总数 220；最小用例 P1 确认出账 10、P2 缺工单挂起，批次仍含两组完整结果；D03 凭据补齐后 B0002 中确认合计 170，而 B0001 旧快照保持 pending/-150 不变 |
| 按设备已签同一计数周期与真实事件号归属，班界不重置累计；工单给周期首笔起始总量；单独确认重启 | A、E | 跨 A/B/C 班与跨日事件在同一 `CYC-D01-20261210` 内连续累计；首笔基线=工单 1000；中文表头 CSV 别名导入成功；勘误仅凭 `old_reading=110` 命中末笔并把周期总数 10 改为 15 |
| 勘误点名实际旧读数、当前版重出受影响事件与替换条目、按批次版本看完整新结果、不收半修批、旧版可逐笔对账 | C、E、F | `replacements_B0001_B0002.csv` 记录 H04 替换与 follower H05；`increments_B0002.csv` 完整 22 笔；错误勘误（旧读数不存在）构建抛错且当前版仍为 B0002、历史仍两版；`show/diff/archive/versions` 与 JSON 快照可打开 B0001 逐笔对账 |

最近一次完整结果：`acceptance/ACCEPTANCE_REPORT.txt`（6 场景全部 PASS，255 项断言）。示例数据的预期数字可在 `examples/meter_ledger/out/` 直接核对。

## 作为库使用

```ruby
require "meter_reconciliation"

ledger = MeterReconciliation::Ledger.new
ledger.load_devices_csv("case/devices.csv")
ledger.load_work_orders_csv("case/work_orders.csv")
ledger.load_restarts_csv("case/restart_results.csv")
ledger.load_events_csv("case/terminal_events.csv")
ledger.load_events_csv("case/handover_supplement.csv")

v1 = ledger.build_batch(kind: "daily_report", trigger: "首期日报")
ledger.acknowledge(v1.id, party: "总账")

ledger.load_corrections_csv("case/corrections/late.csv")
scope = ledger.affected_groups_for
v2 = ledger.build_batch(kind: "correction", trigger: "迟到勘误", recompute: scope)

ledger.diff(v1.id, v2.id).changed_entries.each { |entry| ... }
MeterReconciliation::ReportWriter.write_all(ledger, "out")
ledger.save_json("out/ledger_snapshot.json")
```

## 设计取舍

- 仅依赖 Ruby 标准库与本仓库 `csv`，不引入 minitest/ActiveSupport（该运行时未安装 `test-unit`）；验收器自带断言与进程级 CLI 验证，任何装有 Ruby 3.3 的环境均可直接运行。
- 增量采用相邻生效读数差分；对周期内部读数的勘误会在被改事件与紧邻后续事件之间重新分配区间产量，周期端点不变时总数守恒，受影响班次小计会变化——这正是“核实际受影响的后续明细和总数”的语义；对周期末笔读数的勘误则会改变周期总数（场景 E 覆盖）。
- 幂等身份限定为设备签名周期内的真实事件号；不同周期或不同设备的同号事件互不影响。
