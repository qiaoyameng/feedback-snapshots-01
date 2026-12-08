# 数据字典嵌套规则回归（Data Dictionary × Dry::Schema）

本目录交付一个可在终端重复执行的回归，刻画并锁定“数据字典上记录的
Dry::Schema 嵌套规则”与“进程中实际编译的 Processor 入口”之间的一致性。
所有被测入口都是**真实的 `Dry::Schema::Processor`**（经仓库 `lib/` 源码编译），
没有任何 mock；失败回执、错误路径、类型强转、数组裁剪与编译耗时均来自
Dry::Schema 1.17.0 的真实行为。

## 一键运行

```sh
# 主入口：人类可读报告，全部通过退出码 0，否则 1；运行器自身异常退出 2
./regression/run.sh

# 机器可读 JSON 报告（同时写入 tmp/regression/report.json）
./regression/run.sh --json

# RSpec 镜像：58 项检查各生成一个 example，另有 4 个验收示例（共 62 例）
./regression/run_spec.sh
# 或在仓库根目录用既有 rspec 环境：
rspec spec/regression/data_dictionary_regression_spec.rb

# 便捷包装 / Rake 任务
./bin/regression
rake regression
```

`run.sh` 会自动优先使用仓库内预置的离线 Ruby 环境
（`.gems/ruby/4.0.0/bin/ruby` + `GEM_HOME=.gems/ruby/4.0.0`），并以
`-Ilib` 加载本仓库的 dry-schema 源码，因此**无需联网、无需 `bundle install`**。
也可用 `DDR_RUBY=/path/to/ruby DDR_GEM_HOME=/path/to/gemhome ./regression/run.sh`
覆盖。脚本从任意工作目录调用均可。

实测（本机 macOS / Ruby 4.0.7）：58 项检查约 2–3 秒；连续多次运行结果稳定，
局部刷新/全量重建耗时比约 **0.15–0.17**（阈值 `< 0.5`）。

## 场景与需求对照

故事夹具：一个共享父定义 `:parent_line`（字典声明 `:items` 为字符串数组）
沿两条分支进入**同一个逻辑入口** `:invoice_items`：

- 分支 `:typed_array`（S2 单独更改）：同一数组按 **integer** 类型读取，
  常见数字字符串被强转为 `Integer`；遇非数字成员产出
  `items[1] must be an integer`，路径与原件下标对齐。
- 分支 `:pruned_array`（S3 单独更改）：编译一个真实的
  `before(:value_coercer)` 过滤步骤 `prune_numeric`，先丢弃非数字成员
  （原数组 4 项 → 输出 3 项），再做 integer + `gt: 0` 规则；被丢弃的
  `"junk"` 位于原件下标 1，而真正失败的 `0` 位于原件下标 2，回执路径却
  落在重排后的 `items[1]`——**失败回执对不上原件**。
- 两个分支对共同来件 `{order_no:"PO-7", items:["1","2","3"]}` 故意返回
  **完全相同**的成功值 `[1,2,3]`；生成的“说明页”仅凭这一共同结果发布
  “两分支都已切到新规则（parity confirmed）”。S1 的独立审计用判别来件
  （类型探针、移位探针）与规则指纹证明该结论不成立。
- 进程注册表 `EntryRegistry` 保留每一个编译世代与长生命周期 `LegacyCaller`；
  分支单独更改后，旧世代实例仍可调用并保留其原始回执。

| 任务要求 | 回归中的位置 |
| --- | --- |
| 终端可重复执行的回归 | `regression/run.rb` + `run.sh`（退出码），S7 校验两次独立构建回执逐字节一致；`spec/regression/..._spec.rb` 为 RSpec 镜像 |
| 任一分支单独更改后，逐个实际 Processor 核对类型/过滤/失败路径/值 | S2（仅改分支 A：integer→string+数字格式；核对 A v2 四维度、B 对象与回执不变、旧 A v1 回执）；S3（仅改分支 B：gt 0→2；核对 B v2 四维度与下标映射、A 不变、旧 B v1 回执） |
| 仍在使用的旧实例 | `EntryRegistry` 永久保留世代；`LegacyCaller` 绑定 v1；S2/S3 断言旧 caller 仍返回旧回执、世代仍在注册表中（S2 共 3 世代，S3 共 3 世代） |
| 夹具可调整继承次序 | `World.new(order_profile: :override_last | :parent_last)`；S4 断言两种次序下胜负规则与指纹不同；另有三片段重名键的三种排列 |
| 有重名输入 | 父/分支同名键 `:items` 的 last-wins 覆盖；三片段同名键 `:dup` 三种排列；同一字段名 `:name` 位于 `[:name]` 与 `[:customer,:name]` 两条路径，回执路径不混淆；同一入口名 `:invoice_items` 下两个分支 profile 并存 |
| 故意相同的正常结果 | `Headline::COMMON_INPUT` 下 alpha/beta 输出严格相等；S1 同时断言规则指纹/行为契约不同，`DocsAudit` 用判别探针推翻说明页结论 |
| 验证缺少真实规则证据时哪些历史回执无法还原 | S5 / `ddr/forensics.rb`：FR-01..03 带证据可 `verified`；FR-04 裸回执 `unique`；FR-05 `unique` 但原件定位依赖过滤证据（错位 `[:items,1]→[:items,2]`）；**FR-06 `unresolved`（生产规则已淘汰，现行候选零匹配）**；**FR-07 `ambiguous`（4 个继承/分支候选同复现）**；**FR-08 `insufficient_evidence`（仅存文本，同一文案可由 5 个候选产生）**。不可还原清单被精确断言为 `FR-06`、`FR-08`，归属歧义为 `FR-07` |
| ≥500 个共享若干父定义、覆写各异的实际入口 | S6 / `ddr/scale_catalog.rb`：520 个真实 Processor（E000–E519），共享 `sp0..sp5` 六个父片段 + 刷新目标 `pt_refresh_target`，每个入口有独立 `ov{i}` 覆写片段（6 类规则调色板，指纹 520 个互不相同）；520 个合法来件全部成功 |
| 局部刷新只影响依赖变更且行为需要重算的实例 | `RefreshManager`：依赖图求脏集合 → 按**解析后规则内容指纹**判断是否变化（修订号/被同名覆写遮蔽不算行为变化）→ 仅重编译变化实例并保留旧世代。精确分组：130 个依赖 PT（65 live + 65 被 `:target_metric` 覆写遮蔽），重算 **65**、跳过 **65**（Processor `object_id` 不变、仅 1 世代）、无依赖 **390**（对象不变） |
| 编译耗时低于同进程全量重建一半 | 同一进程内 `ScaleCatalog#benchmark_refresh`：3 轮全量重建取最佳 vs 3 次真实开关局部刷新取最佳；断言 `ratio < 0.5`（实测 ~0.15），并附带结构比例 65/520=0.125 作为不依赖计时噪声的旁证 |

## 报告怎么读

- 每个 `[PASS]/[FAIL]/[ERROR]` 对应 `Harness` 中的一个命名检查；失败时打印
  期望值/实际值或异常回溯。
- 结尾的“规模与局部刷新”段给出 520 入口数、分组、刷新决策计数、
  全量/局部毫秒数与比例。
- “历史回执取证分类”段给出 FR-01..FR-08 的取证状态与候选匹配。
- `--json` 输出与 `tmp/regression/report.json` 包含每个检查的
  section/name/status/detail/duration 与全部 metrics，便于外部判定。

## 代码布局

```
regression/
  run.sh                 # 终端入口（自动配置 .gems 离线环境）
  run_spec.sh            # RSpec 镜像入口
  run.rb                 # 运行 Harness、打印报告、写 JSON、退出码
  README.md
  lib/
    data_dictionary_regression.rb  # 装载 dry-schema + 全部组件；Check/Report/Assertions
    ddr/canonical.rb     # 确定性归一化与 SHA256 内容指纹、回执归一化
    ddr/filters.rb       # 真实 before(:value_coercer) 数组裁剪策略 + 下标映射
    ddr/dictionary.rb    # Fragment/Dictionary/EntryPlan/ResolvedSpec/Contract
    ddr/compiler.rb      # 纯数据规则规格 -> 真实 Dry::Schema DSL/Processor
    ddr/registry.rb      # Generation/LegacyCaller/EntryRegistry/RefreshManager
    ddr/receipts.rb      # Receipt/Evidence/Candidate/Reconstructor/对齐审计
    ddr/docs_page.rb     # 说明页投影 + 基于判别探针的 parity 审计
    ddr/world.rb         # 头条夹具：父/分支规格、探针、独立变更、次序矩阵
    ddr/forensics.rb     # 历史回执档案与 FR-01..FR-08 取证表
    ddr/scale_catalog.rb # 520 入口生成、合法输入工厂、增量刷新与计时基准
    ddr/harness.rb       # S1..S7 共 58 项检查
spec/regression/
  data_dictionary_regression_spec.rb  # 同一 Harness 的 RSpec 镜像（62 例）
bin/regression           # -> regression/run.sh
```

## 调整夹具

- 改继承次序：给 `World.new(order_profile:)` 传 `:override_last`/`:parent_last`，
  或在 `OrderMatrix.duplicate_key_permutation(order)` 中传入任意片段 id 排列；
  新片段在 `World#chain_for` / `Scale.plans` 中登记即可。
- 加分支变更：在 `Headline` 中新增规格构造器与 `World#change_*!`，
  并在 `harness.rb` 增加“仅改该分支”的核对段（类型/过滤/失败路径/值 +
  未改分支隔离 + 旧世代回执）。
- 改规模：`DDR::Scale::ENTRY_COUNT`（默认 520，要求 ≥500）；
  分组规则在 `Scale.target_group?/shadow_group?`（`i % 8`），
  计时阈值断言在 S6 末尾。
- 新增历史回执：在 `ForensicLab.build` 中用真实 Processor 捕获
  `Receipt`，选择 `sealed`/`bare`/`messages_only` 证据级别并登记预期分类。

本回归只新增 `regression/`、`spec/regression/`、`bin/regression` 与
`Rakefile` 中的一个任务，不修改 `lib/dry/schema` 任何库代码；它是针对
Dry::Schema 既有真实语义的一致性/防回归契约。
