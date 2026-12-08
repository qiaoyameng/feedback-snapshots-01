# 仓储货位：两代日报判定与对照

本目录是一套可终端运行的判定说明与对照。它不依赖外部服务，只用本仓库自带的、已安装到 `../.gems` 的 `dry-schema` 及其依赖，由真实 `Dry::Schema::Params` / `Dry::Schema::JSON` 读入两代原件与历史材料。

## 运行

在本仓库根目录（`workspace/`）执行：

```sh
BUNDLE_GEMFILE=.gsb/Gemfile BUNDLE_PATH="$PWD/.gems" \
  bundle exec ruby -Ilib -Iwarehouse/lib warehouse/bin/warehouse
```

断言版本：

```sh
BUNDLE_GEMFILE=.gsb/Gemfile BUNDLE_PATH="$PWD/.gems" \
  bundle exec rspec -Ilib -Iwarehouse/lib warehouse/spec/judge_spec.rb
```

两条命令都不访问网络，重复执行会重建 `warehouse/tmp/` 下的场景与六万货位档案。

## 目录

- `lib/warehouse/schemas.rb`：两代原件、签发文档、回执、撤回与汇总的真实 schema。
- `lib/warehouse/integration/`：新版接入（JSON 适配器 + JSON schema）。删除该目录即可“去掉新版接入”。
- `lib/warehouse/events.rb`：旧 Params 适配器与撤回适配器；状态含义在这里被证据化。
- `lib/warehouse/projection.rb`：按生效区间分段投影；另含一个有意保留的朴素合并，用来复现回归。
- `lib/warehouse/reports.rb`：裁列渲染与“空白是否可判定”的判据。
- `lib/warehouse/service.rb`、`disk.rb`、`documents.rb`：签发、撤回、汇总的三段写出与可中断点。
- `lib/warehouse/reader.rb`：只读磁盘的重启视角；`report_status` 给出可判定/不能判定。
- `lib/warehouse/archive.rb`：把已签发物导出为归档，并在不加载新版的情况下复核。
- `lib/warehouse/judge.rb`、`scenarios.rb`、`catalog.rb`：判定数据与 60,000 货位基准。
- `bin/warehouse`：终端说明；`bin/offline_recheck.rb`：离线复核子进程入口。

## 判定规则

| 输入 | 旧 Params | 新 JSON |
| --- | --- | --- |
| 键存在且为空串 `""` | 过滤为 `nil`，记为 **待核** | 不是 `nil`；非空类型拒绝，**必须显式写 `null`** |
| 键存在且为 `null` | 不适用（空串已覆盖） | 记为 **停用** |
| 键不存在 | **沿用** | **沿用** |

签发与撤回都以“正文 + 回执 + 摘要一致”为可判定；只有正文或只有回执都判为不能判定。日报的裁列只是版式：被裁掉的列仍把状态和来源存进格子的 `evidence`，所以“版面空白”不等于“不能判定”。没有签发证据的空白格才判为不能判定。

## 对照结论

- **两代历史**：晚到的旧件、只剩报表的重投件都不进入对方代际的投影；朴素合并会把已签发的 `停用` 改回 `待核`，因此被单独隔离用于复现，不用于改历史。
- **部分撤回**：撤回只裁掉自己的时间窗（例如 10:00–10:15），10:15–10:30 的 `停用` 保留，不会外溢到整天或另一代。
- **六万货位**：日分片为 60,000 × 30 天。单货位当天 10 分钟变更只重写 1 个分片、只重算该格受影响区间；实测增量读取约占全月回放的 3.33%，低于十分之一。
- **去掉新版接入**：已签发的新版报告与数量仍可由归档中的正文、回执与签发时证据复核；`bin/warehouse` 会在子进程中删除新版 schema/适配器后再跑一次复核并报告“是否加载新版=否”。
