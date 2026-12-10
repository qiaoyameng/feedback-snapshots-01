# 日报按地区和日期追库存 —— 三窗交付对账（GSB1109-PERSONAL-63050）

本目录是题面场景的可运行交付：一个基于仓库内 `httparty` 的日报库存追更/对账程序。
它把「旧站 / 省略日期的备用站 / 甲 / 乙 / 周一 / 周二」的迁移故事，落成三个可独立
查看的交付窗口，并对证据、去重、冲突、历史做了确定性处理。

## 题面不变量 → 实现位置

| 题面要求 | 实现与产物 |
| --- | --- |
| 日报按地区和日期追库存 | 窗口键统一为 `<region>-<date>`：`jia-monday`（甲·周一）、`jia-tuesday`（甲·周二）、`yi-tuesday`（乙·周二），见 `lib/daily_inventory/codes.rb` |
| 旧站已交甲周一 | 甲周一作为 `predelivered` 种子证据载入账本，`request_performed=false`；编排器不为该窗发起任何请求，见 `runner.rb#load_predelivered` |
| 甲周二跳到省略日期的备用站 | 备用站地址为不带日期的 `http://backup.../reports/jia`，同一 URL 按调用次序返回脚本响应，见 `scenario.rb` |
| 备用站第一份正文实际标周一 | `BodyParser` 以**正文声明**（JSON/中文键/HTML）归一化地区与日期；该到达在甲周二页面记为 `declaration_mismatch`，并作为跨窗到达附到甲周一证据 |
| 甲周二旧站结果迁移途中才回来 | 计划中保留旧站 `/reports/jia/tuesday` 来源（角色 `late_result_during_migration`），与备用站两份回复一起收集后再对账 |
| 备用站后来也发真正的甲周二 | 同一日期省略 URL 的第 2 次调用返回正文自标周二的正式内容 |
| 保留实际请求地址与正文声明证据 | 每条证据同时保存 `requested_url`、`actual_url`（HTTParty 响应最终地址）、状态、时间、正文 SHA、原始正文文件与声明，见 `evidence.rb`、`artifacts.rb` |
| 甲周一无额外请求 | 验收断言传输层请求 URL 中没有任何 `jia/monday`，且 `jia-monday.request_count == 0` |
| 甲周二两份都到也只入账一次 | 账本按窗口键 upsert，每窗恰好 1 条 `LedgerEntry`；两份到达进 `sources`，见 `ledger.rb` |
| 两个来源正式内容不同时不能靠响应先后遮住冲突 | 按正式库存内容指纹分组：指纹不同即 `status=conflict`，`resolution=nil`，两组内容与全部 URL 并列；对账是纯函数，验收用正反两种到达排列证明顺序无关 |
| 乙周二仍正常结清 | 旧站 `/reports/yi/tuesday` 单一来源 → `settled`，生成独立页面与历史 |
| 三窗各一个可查看交付结果 | `daily_reports/windows/<key>.html`（自包含内联样式，可 `file://` 直接打开）+ 同名 `.json` |
| 三窗历史能独立打开 | `daily_reports/history/<key>.jsonl` 逐窗事件流，每行一个 JSON 事件；页面内嵌时间线 |

## 一键自检（无网络、无额外 gem）

```sh
bundle exec ruby daily_inventory/acceptance.rb
```

96 条断言覆盖：产物存在性、请求集合与次数、甲周一零请求、误标周一的归类、
甲周二一条账本/两个来源/冲突并列、等内容去重变体、到达排列无关性、中文/HTML
正文解析、模拟站点路由，以及 CLI 子进程（含 `--fail-on-conflict` 退出码 3）。
全部通过时输出 `ACCEPTANCE PASSED`，退出码 0。

## 运行内置场景并生成三窗交付物

```sh
bundle exec ruby bin/daily-inventory demo
# 产物默认写入仓库根的 daily_reports/
bundle exec ruby bin/daily-inventory demo --output /tmp/daily_reports
bundle exec ruby bin/daily-inventory demo --no-conflict   # 两份甲周二内容一致的去重变体
bundle exec ruby bin/daily-inventory demo --fail-on-conflict  # 有冲突时退出码 3
```

生成后直接打开：

- `daily_reports/index.html` —— 三窗总览与 7 项不变量状态
- `daily_reports/windows/jia-monday.html`
- `daily_reports/windows/jia-tuesday.html` —— 冲突并列对比（大米 120 vs 128）
- `daily_reports/windows/yi-tuesday.html`

命令行查看：

```sh
bundle exec ruby bin/daily-inventory window jia-tuesday --open
bundle exec ruby bin/daily-inventory history yi-tuesday --print
```

## 对真实 HTTP 站点做端到端联调

仓库自带零依赖模拟站点（标准库 `socket`，无需 WEBrick），复现题面的旧站+备用站
脚本与时序：

```sh
# 终端 A：启动模拟站（默认 127.0.0.1:9100，旧站甲周二延迟 250ms）
bundle exec ruby bin/daily-inventory mock --port 9100 --conflict

# 终端 B：用 HTTParty 对真实端口跑标准三窗计划
bundle exec ruby bin/daily-inventory run-live \
  --old http://127.0.0.1:9100/old \
  --backup http://127.0.0.1:9100/backup \
  --output daily_reports_live

# 内容一致的去重变体：模拟站用 --no-conflict 重启后再跑 run-live
```

模拟路由：

- `GET /old/reports/jia/monday`、`/old/reports/jia/tuesday`、`/old/reports/yi/tuesday`
- `GET /backup/reports/jia`：第 1 次返回正文标周一的旧档，第 2 次起返回真正甲周二
- `GET /health`

外部验收探针也可以直接实现自己的两台站点，然后用下面的 `run --config` 或 Ruby API
驱动；客户端只依赖「URL 可达 + 正文可解析」，不依赖模拟站。

## 自定义 JSON 计划

```sh
bundle exec ruby bin/daily-inventory run --config my_plan.json --output out/
# 加 --transport scripted 可回放 config["scripts"]（用于离线复现）
```

计划结构（字段均可被解析器宽容识别；正文推荐使用下面的规范信封）：

```json
{
  "name": "my-run",
  "windows": [
    {
      "key": "jia-monday",
      "label": "甲·周一",
      "predelivered": {
        "window_key": "jia-monday",
        "station": "old",
        "role": "old_station_already_delivered",
        "requested_url": "http://old.example/reports/jia/monday",
        "actual_url": "http://old.example/reports/jia/monday",
        "status": 200,
        "body": { "region": "jia", "date": "monday", "inventory": [] }
      }
    },
    {
      "key": "jia-tuesday",
      "label": "甲·周二",
      "sources": [
        { "window_key": "jia-tuesday", "station": "backup", "role": "fallback",
          "url": "http://backup.example/reports/jia" }
      ]
    }
  ],
  "scripts": {
    "http://backup.example/reports/jia": [
      { "status": 200, "body": { "region": "jia", "date": "monday", "inventory": [] } },
      { "status": 200, "body": { "region": "jia", "date": "tuesday", "inventory": [] } }
    ]
  }
}
```

规范正文信封（地区/日期也接受 `甲/乙`、`周一/周二`、中文键 `地区/日期/库存`，
库存支持数组、`{sku: qty}`、中文嵌套等形态）：

```json
{
  "schema": "daily-inventory-report/v1",
  "region": "jia", "region_label": "甲",
  "date": "tuesday", "date_label": "周二",
  "report_id": "JIA-TUE-OLD-20261208",
  "inventory": [
    { "sku": "rice", "name": "大米", "quantity": 120, "unit": "袋" }
  ]
}
```

冲突判定只比较**规范化后的正式库存内容指纹**（排序后的行键/名称/数量/单位），
不比较 `report_id`、签发时间等元数据：内容相同的多份到达视为同一正式内容去重；
指纹不同则登记冲突。

## Ruby API

```ruby
$LOAD_PATH.unshift('lib')
require 'daily_inventory'

result = DailyInventory.run_story('tmp/out', conflict: true)
result.window_result('jia-tuesday').status          # => "conflict"
result.reconciliation.ledger.entry_for('jia-tuesday').sources.map(&:requested_url)
result.summary['invariants']                         # 7 项布尔不变量

# 真实站点
result = DailyInventory.run_live('tmp/live', old_base: 'http://127.0.0.1:9100/old',
                                            backup_base: 'http://127.0.0.1:9100/backup')

# 注入自定义传输（例如自己的 stub / 探针传输）
result = DailyInventory.run_plan(config_hash, 'tmp/out', transport: my_transport)
```

## 产物目录

```
daily_reports/
  index.html                 三窗总览 + invariants
  summary.json               机器可读汇总（每窗状态、请求 URL、7 项不变量）
  ledger.json / ledger.csv   每（地区,日期）一条账本（含 sources 与 content_groups）
  run-evidence.json          全部请求与证据记录（含正文声明）
  windows/<key>.html|.json   每窗可查看结果 / 机器可读结果
  history/<key>.jsonl        每窗独立事件历史（JSONL）
  evidence/bodies/NNN-*.json 原始正文（证据原件）
  evidence/fetches/NNN.json  每次请求的证据记录
  state/ledger-state.json    账本状态快照
```

## 退出码约定

- `0`：运行完成且没有未结清窗口（冲突也算完成——冲突被显式交付而非崩溃）
- `3`：使用 `--fail-on-conflict` 且存在冲突窗口
- `1`：存在传输失败/无有效正文的未结清窗口，或程序异常
- 验收脚本自身：全部断言通过 `0`，否则 `1`

## 文件索引

- 库代码：`lib/daily_inventory.rb` 与 `lib/daily_inventory/`（`codes`、`body_parser`、
  `evidence`、`transport`、`ledger`、`renderer`、`artifacts`、`scenario`、`runner`、
  `mock_station`、`cli`）
- 可执行入口：`bin/daily-inventory`
- 验收探针：`daily_inventory/acceptance.rb`
- 本说明：`daily_inventory/README.md`
