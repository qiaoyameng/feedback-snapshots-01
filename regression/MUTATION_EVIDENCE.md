# 变异自检证据（GSB1109-PERSONAL-62921）

命令：

```sh
.gems/ruby/4.0.0/bin/ruby regression/bin/mutation_check.rb
```

方法：把 `regression/` 完整复制到 `tmp/mutation-check/<name>/regression`，
在副本中对 `lib/commission/` 做定点源码替换注入缺陷，然后用**同一份** RSpec
规格与同一套 vendored 工具链运行。另有一个未变异 `control` 副本验证复制与
运行器本身全绿。判定标准：control 必须 0 failures；每个变异必须导致套件
非零退出且出现失败/错误（KILLED）。

最近一次运行（2026-12-09，Ruby 4.0.7 + RSpec 3.13.2 + 仓库 Dry::Schema）：

| 副本 | 注入的回归类别 | 结果 | failures | errors |
| --- | --- | --- | --- | --- |
| `control` | 无（未变异） | GREEN | 0 | 0 |
| `outer_only` | 只跟踪外层组：`Provenance#resolve` 忽略内层下标，组内任意错误都映射到 `@slot_uids[gid].first` | **KILLED** | 26 | 0 |
| `display_number` | 凭显示号认原槽：按 `display_no.to_i` 在组内反查，`"03"` 与 `"3"` 塌缩、重复号取最后一个 | **KILLED** | 20 | 0 |
| `blank_missing` | 空/缺混淆：CF 写出器对 missing 也输出 `V=`；JSON 写出器对 missing 也写 `"verdict": ""` | **KILLED** | 9 | 0 |

## 各变异首先变红的规格（节选）

`outer_only`（26 条失败，覆盖全部 8 个 E2E 回执逐项用例、两轮重排集合不变、
Provenance 坐标还原、万工序顺序修订）：

- `spec/commission/end_to_end_62921_spec.rb[1:2] … [1:9]`：两种格式 × 四个
  检查点的“每份回执与原签发格位预期逐项吻合”全部失败。
- `spec/commission/provenance_mapping_spec.rb:26`：第二轮 `[:groups,3,:slots,6,:verdict]`
  应还原为显示号 `3` 的 `GA/A-04`，变异后落到 GA 首槽 `GA/A-01`。
- `spec/commission/order_revision_spec.rb:58`：万工序 690 条回执的坐标集合
  在重排后不再一致。

`display_number`（20 条失败）：

- 同样击穿 8 个 E2E 回执逐项用例；`GA/A-03`（显示 `03`，路径下标 2）被
  映射到同组归一化号为 3 的最后一个槽 `GA/A-04`（显示 `3`）。
- `spec/commission/provenance_mapping_spec.rb:40` 的跨组重复 `03` 坐标用例
  失败。

`blank_missing`（9 条失败，精确对应“回写后多出已登记空格”）：

- `spec/commission/counter_form_spec.rb:58` 与 `:69`：CF 回写重开格位树
  不一致，且 `GA/A-04` 行被错误写入 `V=`。
- `spec/commission/process_json_spec.rb:49`：JSON 回写后 missing 槽被写成
  `"verdict": ""`，空键/缺键区别消失。
- `spec/commission/double_correction_spec.rb:40,:52,:67`：连续两次跨组更正
  后，已登记空格集合由预期 3 个膨胀为 7 个（62921 中 4 个 missing 被材料化）。
- `spec/commission/end_to_end_62921_spec.rb:101`：所有回写重开产物与
  `final_slot_states` 逐项不符。
- `spec/commission/scale_10000_spec.rb[1:5],[1:8]`：万工序双格式上
  10,080 槽规模的空/缺计数与回写树断言失败。

结论：该回归套件对题目点名的三类映射/编码回归均有可重复的揭露能力；
变异脚本本身以退出码 0 表示“全部变异被杀死、对照全绿”，任一变异存活时
以非零码退出，可接入终端/CI 重跑。
