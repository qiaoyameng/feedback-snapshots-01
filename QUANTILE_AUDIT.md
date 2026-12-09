# Joblib 分片全局精确最近秩分位审计

面向 GSB1109-PERSONAL-62991 的交付物。实现位于 `joblib/quantile_audit.py`
（核心）、`joblib/shard_quantile.py`（同名别名再导出）、仓库根的
`quantile_audit.py`（根目录 shim），可执行规格测试在
`joblib/test/test_shard_quantile.py`（27 项，全部通过）。

## 解决的问题

把每个 Joblib 分片各自算出的 P50/P95 直接相加或平均，等于让 10 条记录的小
分片和 1000 条记录的大分片持有相同权重；同一批总体记录只要换一种切法，
分位就会变。本工具改为：

1. **只消费一遍源流**：逐个读取密封 Joblib 分片，规范化为
   `(测量编号, 精确数值)` 明细，写入磁盘 SQLite 台账后立即释放分片对象。
2. **按真实测量编号去重**：同一 `measurement_id` 的重复递交（含重发的原
   分片）只占一个秩；不同编号的同值（包括大量真零）各自占秩。
3. **全局精确最近秩**：对去重后的全部有效测量做精确十进制排序，
   `rank = ceil(p * N)`（整数运算：P50 `(N+1)//2`，P95 `(19N+19)//20`），
   与分片边界完全无关。排序键是保序的精确 Decimal 二进制键，`0`、`0.0`、
   `Decimal("0.00")` 同键，秩边界上的重复零不会错位。
4. **每个分位都可回查**：报告给出秩、分位值、严格小于/等于/大于该值的
   实际测量数、同值块的秩区间、同值成员及其来源分片；每个发版还持久化
   完整排名名册 `report_rows`（每行带测量编号、值、基准值、所适用更正、
   递交次数与来源定位），可导出 CSV/JSONL 独立核账。
5. **版本与更正**：密封原片发布 `v1` 后即冻结（载荷与 SHA-256 摘要、
   排名名册不可变）。正式更正凭证入库后发布 `v2`（可选择全部或指定凭证
   集合），得到新的全局分位；`v1` 仍可随时 `verify` 并按原秩复查。
   同一版本号用不同更正集合重复发布直接报 `ReportAlreadyIssued`，不会
   覆盖已发结果。
6. **幂等重发**：分片以文件字节 SHA-256 为内容键；同一原片（或其字节
   完全相同的副本）重复投递直接跳过。即使分片被重新序列化（字节不同），
   测量编号去重仍保证统计不变；全部原始出现记录保留在 `raw_records`。
7. **内存约束**：排序与计数全部在 SQLite 内完成（`cache_size=2MiB`、
   `temp_store=FILE`、WAL），Python 侧只按批流式读写。实测（子进程
   `ru_maxrss`）：24 万样本测试断言峰值 `< 160 MiB`；50 万随机整数样本
   峰值约 **91 MiB**；50 万全零（两个分位都落在 50 万同值块）峰值约
   **80 MiB**，结果与独立 `sorted` 预言机一致。
8. **全部明细留档**：每次 `export_details` 写出报告 JSON、排名名册
   CSV/JSONL、全部原始出现 JSONL、分片清单、更正凭证清单、覆盖汇总和
   验签结果。

## 需求对照

| 题面要求 | 实现位置 | 测试证据 |
|---|---|---|
| 各版全局精确最近秩 P50/P95 | `AuditLedger.publish`、`nearest_rank` | `test_nearest_rank_integer_math_matches_ceil`、`test_global_quantiles_exact_with_identity_dedup` |
| 分位值两侧及同值实际测量数 | `_build_quantile_block` 的 `count_below/equal/above` | `test_duplicate_zeros_at_rank_boundary` 参数化 4 组边界 |
| 覆盖与真实来源可回查 | `coverage`、`report_rows.provenance_json`、`export_details` | `test_export_details_enable_independent_reconciliation` |
| 分片大小差十倍、秩边界重复零不随切法改变 | 全局排序 + 编号去重 | `test_shard_partition_invariance_with_ten_x_size_ratio`、`test_duplicate_zeros_at_rank_boundary`、`test_scale_...` |
| 真重复值 vs 重复递交同一测量 | `measurements` 按 `(source_version, measurement_id)` 收敛；`raw_records` 保留每次出现 | `test_global_quantiles...`（5 次重复）、`test_redelivery...` |
| 原片有测量编号、源版、更正凭证 | 多形态适配器 + `shards`/`corrections` 表 | `test_supported_shard_shapes`（7 种形态）、`test_demo_cli...` |
| 后到更正改新发版；已发结果按原秩持久复查 | `reports`/`report_rows` 写一次 + `verify_report` 摘要与秩重算 | `test_corrections_create_new_version_while_v1_stays_frozen`、`test_verify_detects_payload_tampering` |
| 源流只供应一遍、常驻内存 ≤160 MiB | 单遍流式入库 + SQLite 磁盘排序 | `test_scale_240k...`（子进程峰值断言）、50 万探针实测 |
| 全部明细可供独立核账 | SQLite 台账 + CSV/JSONL 导出 + `verify` | `test_export_details...`、`test_large_tie_is_lean...` |
| 重发原部分片不改变当次统计 | 字节内容键去重 + 测量编号去重 | `test_redelivery_of_original_partial_shards_is_idempotent` |

## 快速开始

环境使用仓库自带 `.venv`（Python 3.12，已 `pip install -e .`）：

```sh
# 生成内置故事数据集（200 个唯一测量：104 个零、96 个正值 1..96；
# 6 个分片记录数 150/20/18/12/8/8；含 16 次重复递交、2 个原片重发副本、
# 1 份正式更正 M-P-085: 86 -> 1000），并跑完入库/发版/验签/导出：
.venv/bin/python -m joblib.quantile_audit demo --out /tmp/qdemo

# 期望关键结果：
# v1 P50 rank=100 value=0   below/equal/above = 0/104/96
# v1 P95 rank=190 value=86  below/equal/above = 189/1/10
# v2 P95 rank=190 value=87  （更正后秩 190 落到原 87）
```

对自己的分片目录做一键审计：

```sh
.venv/bin/python -m joblib.quantile_audit run \
  --state ./audit-state \
  --shards ./sealed-shards ./resend-copies \
  --corrections ./correction-vouchers \
  --versions 'v1=none;v2=all' \
  --export ./audit-export
```

`--versions` 用 `版本=none|all|凭证id,id` 形式、分号分隔；`--state`
放在子命令前后均可（也可用环境变量 `QUANTILE_AUDIT_STATE`）。命令 stdout
是单个 JSON 汇总（含每个版本的精简分位、验签状态、导出路径和
`peak_rss_mib`）；验签失败退出码 3，数据/参数错误退出码 2。

分步用法：

```sh
python -m joblib.quantile_audit ingest --state ./audit-state --input ./shards
python -m joblib.quantile_audit corrections --state ./audit-state --input ./vouchers
python -m joblib.quantile_audit publish --state ./audit-state --version v1 --corrections none
python -m joblib.quantile_audit publish --state ./audit-state --version v2 --corrections all
python -m joblib.quantile_audit verify  --state ./audit-state --version v1
python -m joblib.quantile_audit export  --state ./audit-state --version v2 --out ./audit-export/v2
python -m joblib.quantile_audit coverage --state ./audit-state
```

## 接受的分片格式

主路径是 `joblib.dump` 写出的 Joblib 分片（`.joblib/.pkl/.pickle`，
内部含 numpy 数组也由 `joblib.load` 正常处理）。记录支持：

- 记录字典：`{"measurement_id": "M-1", "value": 12.5, "source_version": "v1", ...}`
  编号键识别 `measurement_id/measure_id/measurementId/id/mid/sample_id/...`；
  值键识别 `value/val/reading/result/measurement/...`（大小写、连字符、
  驼峰均可归一）。
- `(measurement_id, value)` 二元组（或 `(value, measurement_id)` 自动
  定向）、三元组及以上的附加元数据；`dataclass`/namedtuple/带属性对象。
- `{measurement_id: value}` 映射，或 `{id: {"value": ..., ...}}`。
- 列式字典 `{"measurement_id": np.array([...]), "value": np.array([...])}`
  与 numpy 结构化数组。
- 封包信封：`{"shard_id": "...", "source_version": "v1",
  "seal": {...}, "records": [...], "corrections": [.../...]}`；
  信封或记录内嵌的更正凭证会自动入库；`seal` 中若给出
  `records_digest/records_sha256/digest`，会与规范化记录流摘要比对，
  不一致直接报错。
- 额外支持 `.json`（对象/列表）、`.jsonl/.ndjson`（逐行流式）、
  `.csv`（表头 `measurement_id,value`），便于独立核账。

更正凭证字段：`correction_id`（缺省按凭证摘要派生）、
`measurement_id`（必填且必须存在于目标源版，否则
`CorrectionTargetNotFound`）、`new_value`（必填）、可选 `old_value`
（凭证所证原值）、`source_version`（缺省对所有源版生效）、
`authority/issued_at/proof` 等；整份凭证以规范化 JSON 的 SHA-256 留存。

## 报告与核账

`report_<version>.json` 中每个分位块包含：

- `rank` / `rank_one_based`：1-based 最近秩；`probability` 与
  `probability_fraction`；`rank_formula`。
- `value`（原始 JSON 数值）、`value_key`（规范化精确十进制串）。
- `count_below / count_equal / count_above` 与 `counts`；
  `tie_rank_start / tie_rank_end`（同值块在全局名册中的秩区间）、
  `tie_member_count`。
- 同值成员：同值数 ≤ `tie_inline_limit`（20000）时内联
  `tie_members`（编号、值、适用更正、递交次数、来源分片）；更大的同值块
  不在报告里展开（避免内存膨胀），但 `tie_members_inline=false` 并给出
  `tie_detail` 查询方式，全部成员在 `report_rows` 与名册导出中。
- `tie_sources.by_shard`：同值测量在各分片的数量。
- `coverage`：源版、分片清单（shard_id、内容哈希、来源路径、格式、字节
  数、记录数、封条校验）、原始出现数、唯一测量数、折叠的重复递交数、
  值冲突数。
- `corrections_applied`：本版实际应用的凭证及摘要。
- `integrity.report_sha256`：对除 `integrity` 外的规范化（排序键、紧凑
  JSON）载荷计算的 SHA-256。

导出目录：

- `roster_<version>.csv` / `roster_<version>.jsonl`：**全部**有效测量的
  全局秩名册（rank 连续 1..N、值、基准值、更正 id、递交次数、来源
  分片/定位）。
- `raw_records.jsonl`：全部原始出现（含被折叠的重复递交）。
- `shards.json`、`corrections.json`、`coverage.json`、
  `verify_<version>.json`。

直接用 SQLite 独立复查（台账是标准库 `sqlite3` 文件，无专有格式）：

```sql
-- 某版本 P95 秩行
SELECT rank, measurement_id, value_key, correction_id, provenance_json
FROM report_rows WHERE report_version='v2' AND rank=475000;

-- 分位值两侧/同值计数（sort_key 为保序精确键）
SELECT
  SUM(sort_key <  (SELECT sort_key FROM report_rows
                   WHERE report_version='v2' AND rank=475000)) AS below,
  SUM(sort_key =  (SELECT sort_key FROM report_rows
                   WHERE report_version='v2' AND rank=475000)) AS equal,
  SUM(sort_key >  (SELECT sort_key FROM report_rows
                   WHERE report_version='v2' AND rank=475000)) AS above;

-- 任一测量的全部真实来源（重复递交链）
SELECT s.shard_id, s.sha256, r.seq, r.source_version
FROM raw_records r JOIN shards s ON s.shard_key=r.shard_key
WHERE r.measurement_id='M-P-085';
```

`verify_report` 会重算载荷摘要、名册行数、秩连续性与全局有序性，并从
`report_rows` 重算两个分位的秩行与三类计数；任何篡改或不一致抛出
`ReportVerificationError`（CLI 退出码 3）。

## Python API

```python
from joblib.quantile_audit import AuditLedger, run_quantile_audit

with AuditLedger("./audit-state") as ledger:
    ledger.ingest_directory("./sealed-shards")
    ledger.ingest_corrections("./vouchers")
    v1 = ledger.publish("v1", corrections=None)      # 密封原秩，冻结
    v2 = ledger.publish("v2", corrections="all")      # 更正后的新发版
    assert ledger.verify_report("v1")["verified"]
    ledger.export_details("v2", "./export-v2")

# 一次性内存/路径混合入口
result = run_quantile_audit(
    ["./shard-a.joblib", [{"measurement_id": "M1", "value": 1}], ...],
    corrections=[{"correction_id": "c1", "measurement_id": "M1", "new_value": 2}],
    version_specs=[("v1", None), ("v2", ["c1"])],
)
result["reports"]["v1"]["p50"]["value"]
```

`joblib.shard_quantile` 与根目录 `quantile_audit.py`  re-export 同一 API；
`python quantile_audit.py --help` 亦可直接运行。

## 测试

```sh
.venv/bin/python -m pytest joblib/test/test_shard_quantile.py -q
# 27 passed（含 24 万样本子进程内存/正确性测试与 demo CLI 测试；
# 干净机器约 15–25 秒，高负载时更长）

# 仓库基线（.feedback/README.md 指定）：
.venv/bin/python -m pytest -q \
  joblib/test/test_store_backends.py joblib/test/test_memory.py \
  joblib/test/test_numpy_pickle.py \
  -k 'not joblib_format_compatibility and not future_version'
# 本机沙箱禁止 AF_INET bind，test_pickle_in_socket 会因
# PermissionError(EPERM) 失败，与本交付无关；放开网络沙箱或跳过该用例即可，
# 其余 322 项全部通过（5 skipped）。
```

测试用 `joblib.dump` 现场生成密封分片，覆盖：最近秩整数数学与暴力预言机
一致、Decimal 保序键、330 测量精确计数、10:1 大小差的两种切分统计核心
（含同值成员 id 集合）完全相等、4 组秩边界零块（含 N=20/40 时秩恰好
落在零块末端）、重复投递与字节级重发幂等、更正发版与 v1 冻结/冲突拒绝、
篡改检出、CSV/JSONL 独立对账、7 种分片形态、JSONL/CSV 与功能门面、
CLI demo 端到端、24 万样本 `<160 MiB` 且名册独立重算一致、3 万同值大
块的精简报告与完整名册。
