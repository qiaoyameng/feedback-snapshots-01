# GSB1109-PERSONAL-62921 干线试车双格式回归

旧柜台表单（`.cf` / `CFORM/1`）与 JSON 工序表（`.json` / `PROCESS_SHEET/1`）
两条原格式链路的终端可重跑回归。领域代码在 `lib/commission/`，RSpec 规格在
`spec/commission/`，人工签发夹具与逐项预期台账在 `fixtures/`。

## 一条命令重跑

```sh
./regression/run.sh
```

脚本只使用仓库内预置的 vendored Ruby/RSpec（`.gems/ruby/4.0.0`）与仓库
`lib/` 下的**真实 Dry::Schema**，不访问网络、不依赖系统 gem。当前结果：

```
63 examples, 0 failures   （约 4 秒，含 10,080 工序双格式全链路）
```

常用透传：

```sh
./regression/run.sh spec/commission/end_to_end_62921_spec.rb   # 只跑端到端
./regression/run.sh --tag ~scale                                # 排除万工序规格
./regression/run.sh -t "已登记空格"                             # 按名称过滤
```

变异自检（把三类典型回归缺陷注入副本，确认套件会变红）：

```sh
.gems/ruby/4.0.0/bin/ruby regression/bin/mutation_check.rb
```

重新生成万工序夹具（确定性公式，产物已随仓库交付，通常无需执行）：

```sh
.gems/ruby/4.0.0/bin/ruby regression/bin/generate_fixtures.rb
```

## 场景与不变量

- **稳定身份是原签发坐标** `uid = "<组 gid>/<格位 cell>"`（如 `GA/A-04`、
  `GB/B-07`）。界面显示号 `display_no` 只是印刷标签：`"03"` 与 `"3"` 是不同
  工序；`"03"` 在 62921 夹具中出现在 4 个格位（GA/A-03、GB/B-02、GC/C-03、
  GD/D-03），在万工序夹具中每组各一个、共 120 个。
- **空白三态互斥**：`filled`（有值）、`registered_blank`（已登记空格：CF 行内
  `V=` 空段 / JSON `"verdict": ""` 键存在）、`missing`（原本没填的槽：CF 无
  `V` 段 / JSON 无 `verdict` 键）。界面同为空白，回写重开后必须仍是两种状态。
- **Dry 路径是视图下标**：校验载荷经过前置筛选与显示重排，`[:groups, gi,
  :slots/:processes, si, field]` 的数字不再等于原签发顺序。`Provenance` 是
  唯一的下标→坐标台账；回执同时保留原始 `raw_path` 与还原后的 `uid`。
- **跨组更正幂等**：`CORR-62921-01` 把 `GA/A-04`（界面号 3，三号阀）的补件
  结论登记到相邻组 `GB/B-07`。同一更正连续应用两次：第一次
  `missing→filled`，第二次 `changed=false`、增量为空；增量补丁重复投递按
  坐标替换，天然幂等，不会多出已登记空格。

## 端到端链路（`end_to_end_62921_spec.rb`）

对两种格式分别真实执行：

1. 解析人工签发的 `counter_form_62921.cf` 与 `process_sheet_62921.json`；
2. `PreFilter` 前置筛掉 3 项（`GA/A-08` withdrawn、`GB/B-06` exempt、
   `GC/C-06` withdrawn），校验槽位 24 → 21；
3. 三个检查点：签发序 `rev-0-issued`、第一轮组内逆序
   `rev-1-reverse-slots`、第二轮组逆序+显示号字符串字典序
   `rev-2-lex-display`（字典序下 `"3"` 排在所有 `"0x"` 之后，GA/A-04 落到
   组内下标 6）；
4. 每点用真实 `Dry::Schema`（CF 用 `Dry::Schema.define`，JSON 用
   `Dry::Schema.JSON`）校验，回执经 `Provenance` 还原坐标；
5. 一次跨组更正连续应用两次，生成最小增量并计量写出量；增量应用回原始
   格式源、全量规范回写，产物落盘 `regression/.run/scenario-62921/` 后重开；
6. 更正后按签发序复检（11 → 10 条回执，GB/B-07 的 missing 消除）。

`fixtures/case-62921/expected_62921.json` 是手工逐项台账：四个检查点的
每份回执（uid/field/kind/g_index/s_index）、初始与最终空/缺集合、24 个槽的
最终状态。规格把实际回执签名（含按格式段名拼出的原始路径）与台账做**有序
逐项 `eq` 比较**，并对所有回写重开网格逐 uid 比较状态投影。

## 需求覆盖矩阵

| 题目要求 | 载体 |
| --- | --- |
| 两种原格式都经实际 Dry::Schema | `spec/commission/schema_receipt_spec.rb`、`lib/commission/schemas.rb` |
| 两层变长数组 | 两格式夹具 + 全部规格；万工序 120 组 × 84 槽 |
| 前置筛掉若干项 | `PreFilter`；62921 筛 3 项，10k 筛 88 项；被筛项无回执 |
| 两轮不同重排 | `OrderRevision.round_one_reverse/round_two_lex`；E2E 四检查点 |
| 一次跨组更正（连续两次） | `double_correction_spec.rb`、`pipeline.rb`、`correction.rb` |
| 每份回执与原签发格位逐项吻合 | `end_to_end_62921_spec.rb` + `expected_62921.json` |
| 两种格式回写重开逐项吻合 | `counter_form_spec.rb`、`process_json_spec.rb`、`double_correction_spec.rb` |
| 夹具 ≥ 一万工序 | `fixtures/generated/`（10,080 槽，双格式 + `manifest_10000.json`） |
| 相同的局部错误路径 | 四类原型 `type/registered_blank/missing/inclusion` 在 62921 与 10k 同字段路径复现；`scale_10000_spec.rb` 对 690 条回执与独立台账全量比对 |
| 只改变显示顺序的修订 | `order_revision_spec.rb`（数据不变、回执坐标集合不变、下标允许变化） |
| 单笔更正写出量 < 完整回写一成 | `write_volume_spec.rb`：10k 实测 CF 265/576,902 B = **0.00046**；JSON 592/2,010,409 B = **0.00029**（报告 `.run/write_volume_report.json`） |
| 揭露“只跟踪外层组”回归 | 变异 `outer_only`：26 条规格变红 |
| 揭露“凭显示号认原槽”回归 | 变异 `display_number`：20 条规格变红 |
| 揭露“空/缺混为一谈”回归 | 变异 `blank_missing`（双写器同时注入）：9 条规格变红 |

变异自检最近一次结果见 `MUTATION_EVIDENCE.md`；原始日志在
`tmp/mutation-check/<mutation>/regression/mutation-output.log`。

## 目录

```
regression/
  run.sh                         # 终端入口（vendored ruby + rspec + 仓库 dry-schema）
  bin/generate_fixtures.rb       # 确定性生成 10k 双格式夹具与台账
  bin/mutation_check.rb          # 三类缺陷变异自检（对照组 + 3 变异）
  lib/commission/                # 领域库：model / counter_form / process_json /
                                 # schemas / provenance / receipt / view /
                                 # correction / patch_writer / pipeline
  spec/commission/               # 9 个规格文件，63 个示例
  spec/spec_helper.rb
  fixtures/case-62921/           # 手工签发的 CF + JSON + expected_62921.json
  fixtures/generated/            # grid_10000.cf / sheet_10000.json / manifest_10000.json
  MUTATION_EVIDENCE.md
```

运行产物（回写文件、报告、RSpec 状态）写入 `regression/.run/`，已被
`.gitignore` 忽略；变异副本与探针在仓库根 `tmp/`（同样被忽略）。
