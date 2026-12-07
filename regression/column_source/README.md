# Sequel 列来源回归：日结 UNION ALL（发货 / 退款）

一组可复用的 Sequel 列来源（column provenance）回归，覆盖数据字典日结查询的
典型形态：两个 Dataset 的 `UNION ALL`、外层 `from_self` 给合并后的第二列换名、
用另取的批次字段过滤、再按第二列分组。所有来源结论都对照 **Dataset 实际生成的
SQL** 与 **真实 SQLite 读回** 得出，变体之间自行比较，不按两张表的名字手填答案。

## 运行

```sh
# 完整自检：打印每条生成 SQL、每次出组、目录列与来源报告，失败时退出码非 0
ruby regression/column_source/run_regression.rb

# minitest 形式（25 条不变量各一个用例 + 矩阵总览）
ruby -Ilib -Ispec spec/regression/column_source_union_spec.rb
# 或沿用仓库反馈脚本的直接 require 方式
ruby -Ilib -Ispec -e 'ARGV.each { |path| require_relative path }' \
  spec/regression/column_source_union_spec.rb
```

无需安装 `sqlite3` Ruby gem：SQL 由本仓库 Sequel 的 SQLite 方言生成（离线环境下
用 `sqlite3_shim/sqlite3.rb` 满足适配器加载期的 `require "sqlite3"`），真实执行与
目录复查走系统 `sqlite3` CLI 的 JSON 模式（macOS 自带 `/usr/bin/sqlite3`；可用
`SQLITE3_BIN` 指定）。若环境装有真实 `sqlite3` gem，boot 会自动优先使用。

每次运行在 `tmp/column-source-regression/daily_settlement_column_source.sqlite3`
重建库文件（已被 `.gitignore` 忽略），报告末尾打印可用的复查命令，例如：

```sh
sqlite3 -json tmp/column-source-regression/daily_settlement_column_source.sqlite3 \
  "PRAGMA table_info(refund_public_projection);"
```

## 夹具（本机两表各两行，日期交叉）

- `shipment_events`（发货）：`batch_no`、`shipment_id`、`shipped_at`（发货时间）、
  `amount_cents`。两个批次的发货取日分别为 `2026-12-01`、`2026-12-04`。
- `refund_events`（退款）：`batch_no`、`refund_id`、`posted_at`（入账时间）、
  `refunded_at`（退款发生时间）。两个退款日期**交叉**：
  - `BATCH-A`：入账日 `2026-12-02`，发生日 `2026-12-03`；
  - `BATCH-B`：入账日 `2026-12-03`，发生日 `2026-12-02`。
- `refund_public_projection`（部署视图）：只有公开投影
  `batch_no, posted_day, refund_day`（视图体在本地库中存在，仅供 harness 做
  “缺证据”控制读回；字典证据包对该视图不提供定义）。

## 查询形态与变体矩阵

查询按位置约定三列：位置 1 是另取的批次字段 `batch_no`（过滤列），位置 2 是
合并后的日结日（外层 `from_self` 后在 SELECT 中换名，默认 `settle_day`），
位置 3 是辅助日期。

| 检查 | 变体 / 参数 | 自行比较的不变量 |
| --- | --- | --- |
| 02–04 | 夹具 | 目录能定位两表与视图公开列；退款两日期确实交叉；发货两行日期不同 |
| 10–14 | 显示名 `settle_day` → `day_bucket`（A 批次） | 归一化别名后 SQL 完全一致；来源签名逐臂不变；出组相同；外层分组 == 两分支 Dataset 独立读回分解 == 原表日期列预言 |
| 20–25 | 互换退款分支位置 2/3 表达式，外层显示名仍为 `settle_day`（A/B） | 互换后 pos2 退款来源 == 基线 pos3 退款来源（表达式整体移位的位置自比）；发货臂来源不变；来源落到 `refunded_at` 的 `date()`；A/B 出组分别等于 `date(shipped_at)+date(refunded_at)` 的原表预言，且与基线出组可观察地翻转 |
| 30–35 | 退款支换成只有公开投影的部署视图（按互换次序，A/B） | 视图出组 == 互换基表变体；发货支仍精确到 `shipment_events.shipped_at[date]`；退款支只报告 `refund_public_projection.refund_day`，标记 `view_public_column_unresolved` 并给出缺失 `CREATE VIEW` 定义/列映射的证据缺口；`PRAGMA table_info` 能定位公开列；harness 用视图 JOIN 基表的控制读回证实公开列语义，但字典报告不越级 |
| 40–44 | 过滤参数 `BATCH-A` / `BATCH-B` / 不存在批次 | 参数只放行对应原行（按 ID 读回核对）；未知参数出组为空；过滤路径 `settled.batch_no` 解析到位置 1 的两表 `batch_no`，与决定组值的位置 2 取日列不相交，且 `GROUP BY` 来源 == 被换名第二列来源；改参数改变进组原行与出组，但来源槽位不变 |
| 45 | Sequel 默认 `union` 自动包裹 + 额外外层 `from_self` | tracer 穿透 `SELECT * FROM (...) t1` 嵌套层，来源与出组与显式单层 `from_self` 一致 |

## 代码布局

- `column_source_tracer.rb`：`ColumnSourceTracer`，遍历 Sequel Dataset/表达式对象
  （`AliasedExpression`、`Function`、`Identifier`/`QualifiedIdentifier`、
  `BooleanExpression`、compound `UNION ALL` 数组结构、`from_self` 子查询层），
  做位置式 UNION 血缘映射、函数变换记录、过滤/分组列分离与目录证据标注。
- `sqlite_readback.rb`：`SqliteGateway`，真实 SQLite CLI 执行 `Dataset#sql`、
  JSON 读回、`PRAGMA table_info` / `sqlite_master` 目录复查。
- `settlement_scenario.rb`：夹具 DDL/数据、`SettlementQuery` 变体构造器、
  `DictionaryCatalog`（视图无定义证据边界）、`SuiteRunner` 与 25 条自检。
- `sqlite3_shim/sqlite3.rb`：离线加载 Sequel SQLite 适配器所需的最小驱动桩。
- `run_regression.rb`：独立入口，输出完整证据报告并以退出码表示成败。
- `spec/regression/column_source_union_spec.rb`：同一矩阵的 minitest 包装，
  每条检查一个用例。

## 为什么不是手填答案

期望来源不写成 “`settle_day` 必须等于某张表的某列” 的静态表名答案：改名变体与
基线逐臂比签名；互换变体用“移位前后位置槽位互相对应”自比；视图变体与互换基表
变体比真实出组；每组出组都用两种独立读回核对——分支 Dataset 单独执行后的位置
二合并，以及直接对原表日期列（`date(shipped_at)` / `date(posted_at)` /
`date(refunded_at)`）按批次得到的预言。tracer 报告的关系/列名全部来自 Sequel
表达式树与 SQLite 目录，检查只负责断言这些结构关系与数据一致性。
