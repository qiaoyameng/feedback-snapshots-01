# 供方批次导入：持久回执、崩溃恢复与版次复用

本目录在 `sqlite-utils`（本仓库）之上实现了题目 `GSB1109-PERSONAL-62849`
描述的供方小批次导入流程。所有写入都通过 `sqlite_utils.Database` 完成，
业务行与处理回执在同一个 `db.atomic()` 事务内确认。

## 需求与实现对照

| 题目要求 | 实现位置 | 验收测试 |
| --- | --- | --- |
| 每批有稳定文件编号、内容版次、块编号、内容摘要 | `supplier_batch/bundle.py`（`file_id`/`version`/`block_id`/SHA-256 摘要），表 `sb_files`/`sb_versions`/`sb_blocks` | `tests/test_supplier_batch.py::test_digest_is_canonical_and_content_sensitive` |
| 用 sqlite-utils 导入，失败保留可重做的原文件 | `supplier_batch/store.py`（`archive_original_file`、`store_blob`、`sb_content_blobs`）；原始整文件归档到 `archive/originals/<file_id>/<version>/`，块原文归档到 `archive/blobs/<digest>.json` | `test_failed_conversion_preserves_original_pending_record`、叙事测试中的归档断言 |
| 业务行与对应处理回执一起确认 | `BatchStore.commit_confirmation` 在单个 `self.db.atomic()` 内写 `sb_receipts` + `sb_item_landing` + 块状态 + 投递记录 | `test_processed_block_commits_rows_and_receipt_together`、`test_failed_confirmation_rolls_back_business_rows_and_receipt`（触发器回滚） |
| B 已 commit 但外层未收到成功，重启后 A、B 各落一次 | 回执与业务行同事务；`SupplierBatchImporter.recover` 对账耐久回执；重复投递走 `already_confirmed` 幂等返回 | `test_recover_reconciles_committed_block_after_ack_loss`、`tests/test_supplier_scenario_narrative.py`、`tests/test_supplier_scenario_demo.py`（真实 `os._exit(86)` 子进程） |
| C 的不可转换值保留为带原值的待处理记录 | `StrictSchemaConverter` 严格转换抛 `BlockConversionError`；`sb_pending_records` 保存原始载荷、字段、原值 `面议` | `test_catalog_converter_parses_numeric_strings_and_rejects_bad_value`、叙事测试 |
| 同一路径换成 v2 不能当成一次恢复 | 身份键是 `(file_id, version)`；`register_file` 对同路径新版次新建 `sb_versions` 行，v1 状态与归档原样保留 | `test_same_path_new_version_is_a_distinct_edition`、叙事测试 |
| v2 只复用同摘要的 A；B、C 重新处理；v1 的 B 不算 v2 已收 | `process_block` 先按版次清单摘要校验，再查同摘要的历史 `processed` 回执做 `reused`（新回执 `source_receipt_id` 指回旧回执）；摘要不符直接 `digest_mismatch` | `test_cross_version_reuse_links_new_receipt_to_source`、叙事测试 |
| v2/B 临时重传旧内容，再发正确摘要和块 | 叙事编排先投递 `B_V1_ROWS`（摘要 `DIGEST_B_V1` ≠ v2 清单 `DIGEST_B_V2`）被拒并留痕，再投递新 B | 叙事测试中的 `stale v2/B ... rejected` 检查、报告第四节 |
| 齐件以后才切到 v2；齐件前仍可查看已发布版 | `quorum_status` 要求每个块都有与清单摘要一致的回执；`promote_version` 在一个事务内把版次行 upsert 进 `supplier_items`、翻转 `sb_files.published_version`、写发布事件与变动集；`view_version` 可查任意版次 | `test_published_pointer_stays_on_previous_version_until_quorum` |
| 回单可复查哪次用了旧块、哪些变动属于新版本及实际重处理行 | `sb_receipts.action`（`processed`/`reused`/`already_confirmed`）、`sb_receipts.source_receipt_id`、`sb_publish_changes.category`（`reprocessed`/`carried_reused`）、`SupplierBatchImporter.audit_report`、CLI 中文报告 | 叙事测试全部审计断言；`python -m supplier_batch scenario` 输出报告 |

## 运行

```sh
# 1) 本任务新增的全部测试（15 个）
.venv/bin/python -m pytest -q -o addopts= tests/test_supplier_batch.py \
    tests/test_supplier_scenario_narrative.py tests/test_supplier_scenario_demo.py

# 2) 题目基线（sqlite-utils 原子事务测试，29 个）
.venv/bin/python -m pytest -q -o addopts= tests/test_atomic.py

# 3) 一键跑完整叙事并打印中文回单复查报告（进程内崩溃注入，22 项自检）
.venv/bin/python -m supplier_batch scenario --workdir "$TMPDIR/sb-demo"

# 4) 真实子进程崩溃/重启演示：phase1 在 B 提交后 os._exit(86)，
#    驱动脚本把同路径文件换成 v2，phase2 新进程恢复并完成 v2
.venv/bin/python examples/run_supplier_scenario.py --workdir "$TMPDIR/sb-real"
```

完整仓库测试（除缺少可选依赖 `hypothesis` 的两个模块外）：
`1609 passed, 17 skipped`（含本任务新增 15 个测试）。

## 目录结构

- `supplier_batch/bundle.py`：导入信封解析、规范 JSON 与块内容 SHA-256 摘要。
- `supplier_batch/conversion.py`：声明式严格行转换（`str/int/float`），
  不可转换值携带原值抛出。
- `supplier_batch/store.py`：SQLite  schema、归档/Blob、回执与着陆行的
  原子提交、恢复事件、齐件判定、版次发布与变动集。
- `supplier_batch/importer.py`：`SupplierBatchImporter` 编排
  （注册 → 校验摘要 → 幂等/复用/转换 → 原子确认 → 齐件发布 → 恢复/审计）。
- `supplier_batch/scenario_data.py`：题目 v1/v2 的 A/B/C 数据与摘要常量。
- `supplier_batch/scenario_runner.py`：完整叙事编排、22 项自检与中文报告渲染。
- `supplier_batch/demo_worker.py` + `examples/run_supplier_scenario.py`：
  真实进程崩溃与重启演示。
- `tests/test_supplier_batch.py`：机制与不变量单测（12 个）。
- `tests/test_supplier_scenario_narrative.py`：题目叙事验收测试（1 个）。
- `tests/test_supplier_scenario_demo.py`：CLI 与真实崩溃示例的子进程测试（2 个）。

## 数据库表（`state/supplier.db`）

- `sb_files`：稳定文件编号 → 当前路径、`published_version` 发布指针。
- `sb_versions`：`(file_id, version)` 版次、块顺序、各块权威摘要、状态。
- `sb_blocks`：`(file_id, version, block_id)` 槽位状态
  （`pending/confirmed/failed/mismatch`）、最近回执。
- `sb_content_blobs` + `archive/blobs/<digest>.json`：内容寻址的原始块载荷。
- `sb_deliveries`：每次投递尝试（`processed/reused/already_confirmed/
  conversion_failed/digest_mismatch`）及是否匹配清单摘要。
- `sb_receipts`：不可变处理回执，`UNIQUE(file_id, version, block_id, digest)`
  保证同一坐标+内容只有一张确认回执；`action='reused'` 时
  `source_receipt_id` 指向被复用的旧回执。
- `sb_item_landing`：每个新处理块的业务行（版本+块分区，随回执同事务写入）。
- `sb_pending_records`：失败块的待处理记录，含原始载荷与坏值。
- `sb_recovery_events`：重启对账事件（`confirmed_committed` /
  `block_awaiting_redo`）。
- `sb_publish_events` / `sb_publish_changes`：版本切换事件与逐行变动
  （`insert/update/unchanged` × `reprocessed/carried_reused`）。
- `supplier_items`：当前已发布版次的业务表（复合主键 `(pub_file_id, sku)`），
  发布事务内整体 upsert 并带来源版次/块/回执/是否沿用旧块标记。

## 回单复查示例

```python
from supplier_batch import SupplierBatchImporter

imp = SupplierBatchImporter("work/state/supplier.db", "work/archive")
report = imp.audit_report("SUP-GSB1109-62849")

# 哪次使用了旧块：v2/A -> v1/A
for reuse in report["reuse"]:
    print(reuse["version"], reuse["block_id"], "->",
          reuse["source_version"], reuse["source_block_id"],
          reuse["receipt_id"], reuse["source_receipt_id"])

# 新版本实际重新处理的行（按发布变动集类别）
for event in report["publish_events"]:
    for change in event["changes"]:
        if change["category"] == "reprocessed":
            print(event["to_version"], change["item_key"], change["change_kind"])

# v1 仍可查看（含旧 B 内容与 C 待处理记录）
print(imp.view_version("SUP-GSB1109-62849", "v1"))
```

等价 SQL：

```sql
-- 全部回单
SELECT version, block_id, action, digest, source_receipt_id, row_count
FROM sb_receipts WHERE file_id = 'SUP-GSB1109-62849' ORDER BY created_at;

-- 旧块复用链路
SELECT r.version, r.block_id, r.receipt_id AS new_receipt,
       s.version AS src_version, s.block_id AS src_block,
       r.source_receipt_id AS old_receipt
FROM sb_receipts r JOIN sb_receipts s ON r.source_receipt_id = s.receipt_id
WHERE r.action = 'reused';

-- v1/C 的原始坏值待处理记录
SELECT bad_field, bad_value, original_payload_json FROM sb_pending_records
WHERE file_id='SUP-GSB1109-62849' AND version='v1' AND block_id='C';

-- v2 发布时哪些行是实际重处理、哪些沿用旧块
SELECT item_key, change_kind, category, receipt_id
FROM sb_publish_changes WHERE event_id = (
  SELECT event_id FROM sb_publish_events
  WHERE file_id='SUP-GSB1109-62849' AND to_version='v2'
  ORDER BY created_at DESC LIMIT 1);
```

## 场景时间线（自检全部通过）

1. v1 文件位于稳定路径 `incoming/supplier_import.json`，含 A/B/C。
2. 运行 1：A 处理成功（回执 `processed` + 2 行业务行同事务）。
3. B 的业务行与回执原子提交；崩溃钩子在提交后、成功回执返回前抛出
   `OuterAckLost`（真实示例用 `os._exit(86)`）——数据库中 B 已耐久。
4. C 转换遇到 `price="面议"` 失败：无业务行/成功回执，原始块写入
   `sb_pending_records` 与归档，保留原值。
5. 停机期间供方把**同一路径**文件替换为 v2：A 摘要与 v1 相同，
   B 内容不同（新名称/新价格/新增 B-003），C 价格修正为 `188.00`。
6. 运行 2（新进程/新 `SupplierBatchImporter`）：`recover()` 对账确认
   v1/A、v1/B 各一张回执、各落一次；从归档的 v1 原文件重放，A/B 幂等返回
   `already_confirmed`，C 再次失败并保持同一条待处理记录。
7. 注册 v2（`(file_id, v2)` 新版次，绝不与 v1 合并）：
   - v2/A 摘要命中 v1/A 已确认内容 → 写 `reused` 回执并链接旧回执，不产生新业务行；
   - v2/B 先收到旧内容重传（摘要 `DIGEST_B_V1`），与 v2 清单权威摘要
     `DIGEST_B_V2` 不符 → `digest_mismatch` 留痕、不确认、无回执；
   - 正确的 v2/B（`DIGEST_B_V2`）与修正后的 v2/C 重新处理成功。
8. v2 齐件（A 复用回执 + B/C 新回执且摘要均匹配）→ 单个发布事务切换指针到
   `v2`，`supplier_items` 呈现新 B 与修正 C，变动集标注 A 为 `carried_reused`、
   B/C 为 `reprocessed`；此前 `view_version(..., "v1")` 始终可查旧版。
