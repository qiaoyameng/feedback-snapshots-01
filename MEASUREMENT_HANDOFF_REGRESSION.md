# 设备测量档案交接 · 精度/类型丢失回归套件

针对 GSB1109-PERSONAL-62951 描述的档案交接事故，本仓库新增了一套可执行的
回归系统 `measurement_handoff/` 与 pytest 回归模块
`test/test_measurement_handoff_regression.py`。它用仓库自带的 `bson`
实现真实编码/解码与 Canonical Extended JSON 往返，对同一份 BSON 测量档案
分别重放“普通 JSON”与“Canonical EJSON”两条交接路径，逐条（每个
occurrence）记录：

- 原始 BSON 数字类型（直接读 BSON 类型字节，而非相信夹具声明）；
- 每个检查点承载的值/类型与**第一次丢失精度或类型的环节**；
- 该环节证据所能支撑的**可证区间**；
- 原始直入、普通 JSON 回灌、Canonical 回灌三种**入库接纳结果**；
- 终点同值碰撞组，以及“终点碰巧一致、来源已经错了”的危险组；
- 仅显示回条的历史件保留原文证据、标记未确证并挂起；负零、显式 null、
  未上报值各自独立成类。

## 事故件的复现结论（固定 SPEC 事件，24 条）

| 事件 | 原始证据 | 普通 JSON 路径 | Canonical EJSON 路径 |
|---|---|---|---|
| `SPEC-BND-LOW` | Decimal128 `99.99999999999999999999999999`（<100，应接纳） | 首失 `plain_json_coerce`（精度+类型），终点 `bson_double:100.0`，仍判接纳 | 零丢失，Decimal128 精确保留，判接纳 |
| `SPEC-BND-HIGH` | Decimal128 `100.00000000000000000000000001`（>100，应拒收） | 首失 `plain_json_coerce`，终点同样坍缩为 `100.0`，判定**翻转为接纳** | 零丢失，精确保留，维持拒收 |
| `SPEC-T42-I32/I64/DEC/DBL` | 显示同为 `42` 的 int32/int64/Decimal128/double | 全部坍缩为 `bson_double:42.0`，构成危险碰撞组 | 四种线类型各自保留，数值同组但 `danger=false` |
| `SPEC-BIG-I64-A/B` | int64 `9007199254740992` 与 `9007199254740993` | 归一化后同为 `9007199254740992.0`，`...993` 在 `plain_json_coerce` 首次丢精度 | int64 精确保留 `9007199254740993` |
| `SPEC-NEG0-DBL` / `SPEC-NEG0-DEC` | double `-0.0` / Decimal128 `-0` | 负零符号保留为 `-0.0` 并打 `negative_zero` 标记 | 分别保留 `bson_double:-0.0`、`bson_decimal128:-0` |
| `SPEC-NULL` / `SPEC-MISSING` | 显式 null / 无 `reading` 键 | 两类分别判 `hold_explicit_null`、`hold_not_reported` | 同左，且 null/缺键在 BSON 线类型上可区分（`0x0A` vs 键不存在） |
| `SPEC-RECEIPT-*`（4 条） | 只有显示回条原文 | 原文逐字保留在 ledger，`evidence_verified=false`，一律 `hold_unverified_receipt` | 同左；`SPEC-RECEIPT-BND` 虽显示与边界下侧件同形数字，仍留在 `display_claim:` 命名空间，不被提升为 BSON 类型、不混入边界碰撞组 |

回归还包含一个“端点-only”对照实现 `naive_endpoint_groups`：它只能看到
`SPEC-BND-LOW/HIGH` 终点同为 `100`，无法区分来源；谱系感知回归则额外给出
首失环节、危险标签 `precision_collision` + `eligibility_flip` 与逐条判定。

## 十万条混合测量与一致性/内存验证

默认语料 `generate_specs(total=100000, seed=20261209)`：24 个固定 SPEC 事件
+  seeded 生成的 int32（约 2.48 万）、int64（约 2.37 万）、Decimal128
（约 2.24 万）、double（约 2.79 万）、重复显示值池（6000）、显式 null
（600）、未上报（600）、历史回条（12），ID 全局唯一、同种子可复现。

最终代码上的实测（证据见
`measurement_handoff_output/scale-100k-evidence.json`）：

- 每个变体均为 **100000 行**，每行一个 occurrence，无去重、无丢行；
- 8 卷 vs 16 卷、卷处理次序打乱（seed 777）、源记录顺序打乱后重新分卷
  （shuffle seed 4242）三次比对 `identical=true`，`ledger_digest` 均为
  `9311bcbb3a47bb07f6bb4ca76a3c569bfba0b7568003958bf7735921262f2ab7`，
  逐条结果投影哈希零差异，碰撞组完全一致；
- 全量共 152 个终点同值碰撞组，其中 **71 个为“来源已错”的危险组**；
  普通 JSON 路径 70871 条在 `plain_json_coerce` 首次丢失类型/精度，
  29129 条（double、null、缺键、回条）无丢失；Canonical 路径 100000 条
  全部零丢失、资格翻转 0；普通路径全量仅 1 条资格翻转，正是
  `SPEC-BND-HIGH`（工程植入的边界事故），无次生误翻转；
- 内存：流式处理，主循环不积累记录；100k 仪器化运行 tracemalloc 追踪
  Python 分配峰值约 **39–43 MiB < 64 MiB** 预算
  （`run_audit(memory_budget_mib=64)` 超预算即抛 `MemoryBudgetExceeded`）；
  未插桩的单次 100k 审计约 17 秒。`memory-probe` 子命令输出
  tracemalloc 峰值与 RSS；测试中的内存断言使用 tracemalloc 峰值口径
  （“新增 Python 常驻分配”），RSS 含解释器与一次性语料列表，仅作参考。
- `test/test_measurement_handoff_regression.py` 全套 **16 passed**
  （约 3.5 分钟，含 100k 四变体电池与 2000 行子进程内存冒烟；本机两次
  完整运行分别为 229s / 213s）；`python -m measurement_handoff.cli check
  --curated-only` 为 11/11。

## 运行方式

```sh
# 推荐使用仓库自带 .venv（pymongo/bson 以可编辑方式指向本仓库）
.venv/bin/python -m pytest -q test/test_measurement_handoff_regression.py

# 只跑快速的 24 事件逐条核对（约 13 秒，跳过 100k 电池）
.venv/bin/python -m pytest -q test/test_measurement_handoff_regression.py \
    -k "not acceptance_battery"

# CLI：固定事故集 + 渲染 report.md（产物在 measurement_handoff_output/demo）
.venv/bin/python -m measurement_handoff.cli demo \
    --out measurement_handoff_output/demo

# CLI：完整验收电池（24 事件 11 项检查 + 100k 分卷/次序/内存）
.venv/bin/python -m measurement_handoff.cli check

# 100k 内存探针（JSON：tracemalloc 峰值 / RSS / 是否在 64 MiB 内）
.venv/bin/python -m measurement_handoff.cli memory-probe --total 100000

# 比对两次审计产物（与行序/卷序无关）
.venv/bin/python -m measurement_handoff.cli compare RUN_A/results RUN_B/results
```

无需 MongoDB 服务：所有原始档案都是工作区内生成的长度前缀 BSON 卷。

## 流水线与“第一次丢失环节”

每条记录按下列检查点推进，`PathResult.stages` 保存每个检查点的
`carrier / token / decimal / lineage_kind / loss`，并由
`_first_loss` 给出第一个 `loss != none` 的阶段：

| 阶段码 | 含义 |
|---|---|
| `source_bson_wire` | 从 BSON 字节读顶层字段类型字节（`0x10/0x12/0x01/0x13/0x0A` 或键缺失/字符串回条） |
| `source_bson_decode` | `bson.decode` 后的 Python 承载类型（`int`/`Int64`/`float`/`Decimal128`/`None`） |
| `plain_json_coerce` | 普通 JSON 工具把读数归一化为 binary64（**事故首失点**） |
| `plain_json_text` | 紧凑普通 JSON 交接文本（如 `100.0`、`-0.0`） |
| `plain_json_parse` | 标准 `json.loads` 读回 |
| `plain_reencode_bson` | 再入库 `bson.encode` 后的实际线类型（全部数值变 `0x01 double`） |
| `canonical_ejson_dump` | `bson.json_util` 的 `CANONICAL_JSON_OPTIONS` 导出（`$numberInt/$numberLong/$numberDouble/$numberDecimal`） |
| `canonical_ejson_load` | `json_util.loads` 类型化读回 |
| `canonical_reencode_bson` | Canonical 路径再入库 BSON 线类型复核 |
| `policy_evaluation` | 按 `[0,100]` 包含区间做精确 Decimal 判定 |

丢失性质分 `none / type / precision / precision_and_type`：类型比较以线类型
谱系为准，值比较用精确 Decimal 并单独保留负零符号；因此 int32 `42` 转
`42.0` 记为“仅类型丢失”，而边界 Decimal 对与 `2^53+1` 记为
“精度+类型”。

## 可证区间与接纳语义

- Canonical 路径零丢失时，可证区间为原精确值单点，`range_basis=
  canonical_ejson_exact_type_preserved`；double 经原生往返为
  `binary64_roundtrip_exact`。
- 普通路径终点只有 binary64 时，区间取该浮点的半 ULP 包络
  `[f-ulp(f)/2, f+ulp(f)/2]`（`float64_nearest_rounding_envelope`），
  例如 `100.0` 的包络仍同时包住两个边界原件，说明“同值”背后的真实区间
  差异被记录在案。
- 判定枚举：`accepted` / `rejected_out_of_range` /
  `hold_explicit_null` / `hold_not_reported` /
  `hold_unverified_receipt`。`eligibility_changed` 对比原始直入判定与
  各路径回灌判定；行数始终等于 occurrence 数，资格变化只体现在明细与
  汇总计数中。
- 结果指纹 `ledger_digest` 对每行“剔除物理卷名后的结果投影”做规范
  JSON 哈希，再对全部行哈希排序后聚合，因此分卷数、卷处理顺序、源记录
  顺序都不影响指纹；`collisions.json` 同样按确定性键排序。

## 代码地图

- `measurement_handoff/model.py` — 枚举、`SourceSpec`、`StageObservation`、
  `PathResult`、`LedgerRow`、`CheckResult`。
- `measurement_handoff/policy.py` — `[0,100]` Decimal 区间策略、半 ULP
  包络、精确数值键（不经过 `Decimal.normalize` 的 28 位上下文舍入）、
  回条数字关键词提取。
- `measurement_handoff/bson_wire.py` — 顶层 BSON 类型字节扫描、BSON
  卷流式读写。
- `measurement_handoff/corpus.py` — 24 个固定事故件、十万条种子语料、
  分卷写入与 manifest。
- `measurement_handoff/tools.py` — `PlainJSONTool`（显式 float 归一化的
  普通 JSON 工具）与 `CanonicalEJSONTool`（真实 `json_util` Canonical）、
  双路径阶段追踪与 `process_raw_document`。
- `measurement_handoff/audit.py` — 流式三趟审计、摘要指纹、紧凑哈希
  重复键、碰撞组、`compare_runs`、端点-only 对照。
- `measurement_handoff/acceptance.py` — 11 项逐条验收 + 十万条分卷/次序/
  内存电池，供 CLI `check` 与 pytest 共用。
- `measurement_handoff/report.py` — 中文 `report.md` 渲染。
- `measurement_handoff/cli.py` / `memory.py` — 命令行与内存测量。
- `test/test_measurement_handoff_regression.py` — 16 个 pytest 用例。
- `measurement_handoff_output/demo/results/` — 24 事件的真实产物
  （`ledger.jsonl`、`collisions.json`、`summary.json`、`report.md`）。
- `measurement_handoff_output/scale-100k-evidence.json` — 十万条运行的
  汇总指标与三种一致性比对结果。
- `pyproject.toml` — 仅在 `[tool.ruff.lint.per-file-ignores]` 为本套件
  增加针对性忽略（中文报告字符串的歧义 Unicode 检查、CLI print、回条/
  token 命名的 bandit 误报、种子 RNG、报告模板行长/追加循环）；
  12 个新文件均通过仓库配置的 `ruff check` 与 `ruff format --check`。

## 设计假设

- “普通 JSON 工具”按事故机理建模为：导出前把所有测量读数归一化为 JSON
  number（Python `float` / binary64）。这正是普通 JSON 无法表达
  int32/int64/Decimal128 且边界高精度值会坍缩的环节；归一化策略在
  `PlainJSONTool.normalize_reading` 中显式可见、可替换。Canonical 路径
  未做任何自定义编解码，直接使用本仓库 `bson.json_util`。
- 历史回条只从“读数/测量值/显示/value”关键词后提取**声称的显示数字**，
  回条编号、日期中的数字不会被误当成测量值；提取结果仅用于展示与可证
  区间占位，绝不回填为 BSON 类型。
- 内存预算以 tracemalloc 的 Python 分配峰值为口径并由运行器强制；
  流式写入 ledger/collisions，测试进程侧的全量索引仅用于 24 条小集与
  显式 ID 哈希比对，不进入预算测量。
