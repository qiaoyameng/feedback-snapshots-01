# 两厂在制品进度合报（WipMerge）

面向 GSB1109-PERSONAL-63032 的规则引擎：把甲厂（宽表，一行横排多个步骤/班次列）与乙厂（长表，每次操作一行）的在制品复检进度，按 **工单 × 同一工位 × 班次** 核对，产出按班次分列的 **已完成 / 已返工 / 无报告** 联合报表，并保证每个进度都能回溯到原单上的那次出现。

本实现只用 Ruby 3.3 标准库 + 仓库自带的 `csv`（`lib/csv`，3.3.8），无第三方依赖。

## 快速开始

```sh
# 1) 用内置叙事夹具（覆盖题目全部边界情形）重建源卷
ruby examples/scenario/build_fixtures.rb

# 2) 对账并生成报表（参数：作业目录 输出目录）
ruby solution.rb examples/scenario/data examples/scenario/output
#   或： ruby main.rb ...   /   bin/wip_merge ...
#   无参数时自动查找 ./data、./input，最后回退到 examples/scenario/data，
#   默认输出到 <作业目录>/wip_output。

# 3) 运行 195 项无依赖回归检查
ruby test/wip_merge/wip_merge_test.rb
# 也可在题目给定的 Bundler 运行时下运行：
BUNDLE_GEMFILE=.gsb/Gemfile BUNDLE_PATH=.gems \
  .gems/ruby/3.3.0/bin/bundle exec ruby test/wip_merge/wip_merge_test.rb

# 一键复现（重建夹具 + 出报表 + 跑测试）：
sh examples/scenario/run_demo.sh
```

内置样例结果（`examples/scenario/output/` 与根目录 `output/` 各有一份）：

- 25 个班次进度键：**已完成 18、已返工 4、无报告 3**；白班 11/2/2，夜班 7/2/1。
- 跨厂结果冲突 **2** 单（WO-2001、WO-2004），各带两份来件与各自业务日。
- 跨班重关联候选 **6** 组：**2 组归并**（WO-3001、WO-3003），**4 组各自独立**。
- 当前重开逻辑项 **5** 个，其中跨班合并项被重新打开的**恰有 1 项**（WO-3001 / `MG-WO-3001-GX-900`，重开凭据 `RW-9001`）。
- 补发清单**仅 1 行**：WO-4001 旧夜班因晚到凭据由「无报告」变「已完成」；其新一班（2026-12-10 白班）已发布状态保持有效。
- 实际读取 **11 个源卷、55 条操作出现**，每个源卷都有 SHA256、行数与读取时刻回执。

## 输入契约

把一个作业目录交给 CLI；引擎递归发现 `.csv/.tsv/.txt/.json/.jsonl`（排除输出目录与 `.git`），按表头与文件名自适应识别角色。可用 `wip_merge.yml` 显式映射文件与站点（见文末）。

| 角色 | 识别方式 | 内置样例文件 | 关键列（中文别名均可） |
| --- | --- | --- | --- |
| 工单清单（预期 universe） | 文件名含「在制工单/工单清单」或含「应报/责任」列 | `00_在制工单清单.csv` | 工单编号、原单号、工位、工序名称、班次、业务日、责任站点 |
| 甲厂宽表 | 有工单列且存在「步骤关键词 × 班次」横排列、无操作类型列 | `10_甲厂_宽表_在制进度.csv` | `白班_复检`、`白班_复检_发生号`、`白班_复检_确认时间`（夜班同构）；特殊列 `跨班复检_GX-900` 一个单元格用 `;` 或换行捆绑两个班的分段出现 |
| 乙厂长表 | 有工单 + 工序 + 操作类型/结果列，一行一次操作 | `20_乙厂_操作明细.csv`、`30_乙厂_晚到凭据_旧班次.csv`、`40_分段交接_甲厂.csv`、`50_分段交接_乙厂.csv` | 工单编号、原单号、工位、业务日、班次、工序名称、原工序号、操作类型、发生号、关联发生号、来件确认时间、签收状态、签收人、备注 |
| 跨班签单 | 表头同时含「旧发生号」「接收发生号」 | `60_跨班签单.csv` | 签单号、工单、工位、工序、**旧发生号、接收发生号、业务班次**、签单状态 |
| 单班订正 | 文件名含「订正/更正」或含订正单号 + 目标发生号 + 批准班次 | `70_订正批准.csv` | 订正单号、订正目标发生号、原班次、订正后班次、批准班次、批准状态 |
| 新乙表重关联宣告 | 文件名含「重关联/新表/宣告」或宣告单号列 | `80_乙厂_新表_重关联宣告.csv` | 宣告单号、原工序号、涉及班次、涉及旧发生号（`;` 分隔）、接收发生号、宣告内容 |
| 宽表列归属 | 文件名含「列归属」 | `90_宽表列归属.csv` | 文件名、宽表列名、原工序号、可归班次、订正批准班次、订正单号 |
| 已发布快照 | 位于 `published/`、`prior/`、`publications/` 目录 | `published/pub_20261210T2000Z_shift_report.csv` | 发布编号、发布时间(UTC)、工单、工位、工序、班次、业务日、已发布状态、关联组、当时关联决定 |

口径约定：

- **时间**：两厂一律使用「来件确认时间」的 UTC 时刻；带 `Z` 或时区偏移的先换算到 UTC， naive 时间按 UTC 解释。业务日取「业务日」列，缺失时由来件确认 UTC 日期补。
- **状态词汇**：`完成/复检完成/合格/完工` → `complete`；`退回/返工/重做/不合格退回` → `rework`；`签收/重新签收/签认` → `sign`；另有 `correction/relink/handoff` 作为身份证据，不直接改变进度状态。
- 表头归一化会去除 BOM、空白、下划线与各类标点，并内置中英文别名（`工单号/work_order`、`来件确认时间/confirmed_at` 等）。
- 宽表的每一对「值列 + `*_发生号` 伴随列 + `*_确认时间` 伴随列」按词干配对；一个单元格内可用换行或 `;` 捆绑多条带 `[白班]/[夜班]`、`发生号=`、`签收=是`、`来件确认=` 的分段出现，这正是「一条宽表列归两个不同班」的承载方式。

## 规则 → 实现 → 证据对照

| 题目条款 | 实现位置 | 样例证据 / 测试 |
| --- | --- | --- |
| 按工单、同一工位和班次核对 | `lib/wip_merge/model.rb` `Keys.physical_key`；`engine.rb` 按 `[工单,工位,工序,班次,业务日]` 归键 | `test/wip_merge/wip_merge_test.rb` 集成段；`班次进度报表.csv` |
| 复检完成后的返工使该次完成失效，重新签收才恢复 | `model.rb` `StateMachine.reduce`（complete→rework→sign；保留 `historical_reopen_event`） | WO-2001 停在已返工；WO-2002 `B-2002-C→B-2001?` 链 `B-2002-C→B-2002-R→B-2002-S` 恢复；单元测试 `complete -> rework -> re-sign` |
| 两站点时间用来件确认 UTC，原站点和单号可回查 | `headers.rb` `parse_utc/utc_iso`；每个 `Event` 带 `site/source_file/source_rel/source_row/source_column/source_ref/order_no/occurrence_id` 与 `trace` | 所有报表追溯列形如 `20_乙厂_操作明细.csv:2 / 原单号=A-ORD-2001 / 发生号=B-2001-R` |
| 甲一行横排多步骤；乙每次操作一行 | `ingest.rb` `parse_wide`（列展开+伴随列+捆绑段）与 `parse_long`；角色自动判别 | 甲宽表 15 行展开为 A 侧出现；乙长表 25 行；`expand_cell` 单元测试 |
| 甲白夜班都有复检列；乙同名复检先完成后退回；乙另有一笔从未上报 | 宽表 `白班_复检/夜班_复检`；WO-2001 链；WO-2003 仅有下料/装配、复检键无事件 | 类别汇总 18/4/3；WO-2003 无报告且原因含「从未上报复检」 |
| 各班次分别展示已完成/已返工/无报告，且每个进度可查原单那次出现 | `report.rb` 写 `班次进度报表.csv`（中英双表头两份）+ `类别汇总.csv` + `WIP联合进度报表.md` 分桶；测试逐行校验 `.csv:` 坐标 | `machine/shift_progress.csv`、`类别汇总.csv` |
| 晚到旧班次凭据不影响新一班已发布状态；补发清单只覆盖真正改变的工单 | `engine.rb` `build_supplement` 与最新发布快照按键 diff；晚到事件（确认时间晚于发布时刻）附追溯；发布快照不可变、新快照另存 `publications/` | 仅 WO-4001 夜班 `无报告→已完成` 入 `补发清单.csv`；WO-4001 白班 2026-12-10 仍为已完成；WO-4002 晚到重复凭据不产生补发 |
| 同一工单阶段两厂不同结果要标明两份来件和各自业务日，余下照常出件 | `engine.rb` `build_conflicts`；`跨厂冲突.csv` 含双方状态、UTC 来件时刻、业务日、追溯；冲突不阻断报表 | WO-2001、WO-2004 两条冲突；测试断言双方回执/业务日齐全 |
| 分段交接、原工序号改版允许一条宽表列归两个班，订正只批准其中一班 | `90_宽表列归属.csv` + `70_订正批准.csv`；`Ingest.build_correction_overrides!` 生成按发生号的班次覆盖（不改原始行、不波及配对发生），键控时生效 | CORR-3201 仅把 `OLD-8402-N` 白班→夜班；WO-3201 白/夜两键仍各自独立完成；`订正记录.csv` |
| 新乙表宣告两班同一原工序号是同一次复检；归并须签单同时明确旧发生号、接收发生号、业务班次，且两个原发生到齐并分别签收 | `engine.rb` `evaluate_links` 五道闸：`sign_present / sign_triple / receiving_arrived / originals_arrived / separately_signed`；`重关联决定.csv` 输出每项布尔证据与原因码 | WO-3001、WO-3003 全 true→merged；WO-3101 `sign_triple_incomplete`；WO-3102 `originals_not_all_arrived`；WO-3103 `originals_not_separately_signed`；WO-3201 `no_qualifying_sign` |
| 无跨班双签时仍记各自独立；已发布版按当时两次复检核算 | 历史发布认定从 `published/` 快照读取并写入 `prior_decision`；归并只影响当前逻辑项与新快照，旧快照文件不被改写 | WO-3001 决定行 `prior_decision=PUB-20261210T2000Z: independent:...两次复检`；测试断言 |
| 两班各自单核结束后，跨版合并复检又退回，最新报表指出被重开的恰是一项 | `engine.rb` `build_logical_items` 对合并组按「成员原发生 + 接收发生 + 跨版事件」归约为**一个**逻辑项；`reopened` 区分 `merged_cross_shift` 与 `shift` | `重开项.csv` 中跨班合并重开仅 `MG-WO-3001-GX-900`（`RW-9001`，UTC 2026-12-11T03:10Z）；对照 WO-3002 两个独立班次各重开（2 项）、WO-3003 合并后重新签收不重开 |
| 没有重关联的工单不重读源卷；接收人可凭文件位置与实际读取回执确认范围 | 每个源卷一次通读，`ReadReceipt`（绝对/相对路径、SHA256、字节数、mtime、分隔符、表头列数、数据行数、读取 UTC、角色、涉及工单）写 `读取回执.csv` 与 `读取范围.json`；引擎联动阶段不再打开源文件 | 11 条回执路径唯一、SHA256 合法；`scope_rule` 明示只读一遍；测试校验 |

## 输出物（输出目录）

中文主件（便于人工/裁判阅读）与 `machine/` 下英文表头机机件内容一致：

- `WIP联合进度报表.md`：九节联合报表（班次三类汇总、三个分桶明细、补发、冲突、重关联认定与订正、重开项、读取回执）。
- `班次进度报表.csv` / `machine/shift_progress.csv`：每个「工单×工位×工序×班次×业务日」一行，含联合状态、甲乙各自状态与主张、完成/返工/重新签收追溯、关联组与口径。
- `类别汇总.csv` / `machine/category_summary.csv`：各班次 `已完成/已返工/无报告` 计数。
- `补发清单.csv` / `machine/supplement_list.csv`：相对最新已发布快照状态真正变化的键（含晚到凭据追溯与原因）。
- `跨厂冲突.csv` / `machine/conflicts.csv`：两厂不同结果的两份来件、UTC 时刻与各自业务日。
- `重关联决定.csv` / `machine/link_decisions.csv`：每个候选组的五项证据、认定（merged/independent）、原因码、早先发布认定、跨版后是否退回。
- `重开项.csv` / `machine/reopened_items.csv`：当前所有被重开的逻辑项（标注跨班合并项/班次项与重开凭据）。
- `订正记录.csv` / `machine/corrections.csv`、`宽表列归属.csv` / `machine/column_attributions.csv`。
- `读取回执.csv` / `machine/read_receipts.csv`、`读取范围.json` / `machine/scope.json`：读取范围与回执。
- `report.json`：完整结构化结果。
- `publications/PUB-<UTC时间>_shift_report.csv` + `manifest.json`：本次发布的不可变快照；历史 `published/` 输入快照保持不动。

## 显式映射配置（可选）

作业目录放 `wip_merge.yml`，或用 `--config` 指定：

```yaml
sites:
  A: ["data/甲厂_*.csv"]
  B: ["data/乙厂_*.csv"]
roles:
  signoffs: ["data/跨班签单.csv"]
  corrections: ["data/订正批准.csv"]
  attributions: ["data/宽表列归属.csv"]
  relinks: ["data/乙厂_新表_重关联宣告.csv"]
```

未配置时完全靠表头/文件名自适应，因此也能直接对题目后续提供的真实源卷目录运行：

```sh
ruby solution.rb /path/to/两个工厂的源卷目录 /path/to/报表输出目录
```

## 代码结构

- `lib/wip_merge/headers.rb`：表头归一化、中英文别名、班次/工序/结果词表、UTC 解析、SHA256。
- `lib/wip_merge/model.rb`：`Event/LinkSign/Correction/RelinkDecl/PublishedRow/ReadReceipt`、状态常量、`StateMachine`、键构造。
- `lib/wip_merge/ingest.rb`：文件发现、CSV/TSV/JSON/JSONL 读取、角色路由、宽表/长表适配器、伴随列配对、捆绑段展开、订正覆盖、读取回执。
- `lib/wip_merge/engine.rb`：键归并、逐班次裁决、冲突检测、严格重关联闸门、逻辑项归约、重开识别、发布 diff/补发、汇总。
- `lib/wip_merge/report.rb`：全部 CSV/JSON/Markdown/快照输出。
- `lib/wip_merge/cli.rb`、`solution.rb`、`main.rb`、`bin/wip_merge`：命令行入口。
- `examples/scenario/`：叙事夹具生成器 `build_fixtures.rb`、数据 `data/`、已生成报表 `output/`、`run_demo.sh`。
- `test/wip_merge/wip_merge_test.rb`：195 项无依赖检查（单元 + 端到端 + CLI + 重复运行幂等 + 产物校验）。

## 设计要点

- **事件不可变、发布版本化**：源行只被解析一次；当前态由事件链按来件确认 UTC 归约；每次运行写出新快照，旧发布版作为 diff 基准与历史认定证据，不被覆盖。
- **保守归并**：跨班同一次复检的合并是例外而非常态；五道证据闸任一不满足即保留独立，保证已发布版「按当时两次复检核算」始终可复算。
- **异常不阻断**：单文件解析失败记入 `读取范围.json` 的 `skipped_files`，冲突与无报告都作为一等输出，其余工单照常出件。
- **可审计**：报表中的每个状态都带源文件相对/绝对位置、数据行、宽表列名、原单号与发生号；回执带哈希与读取时刻，接收人可独立复核范围。
