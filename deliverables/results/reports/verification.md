# GSB1109-PERSONAL-62853 交付核实报告（verify）

生成时间（UTC）：2026-12-07T17:45:03+00:00

## 附库实时核实（sqlite-utils `Database.attach` + `PRAGMA table_info`）

### 附库 `verify_a` -> sites.sqlite

| cid(0-based) | 列名 | 类型 | PK |
| --- | --- | --- | --- |
| 0 | region | TEXT | 0 |
| 1 | site_name | TEXT | 0 |
| 2 | site_id | INTEGER | 1 |
| 3 | opened_at | TEXT | 0 |
| 4 | tier | TEXT | 0 |

| src_rowid | region | site_name | site_id | opened_at | tier |
| --- | --- | --- | --- | --- | --- |
| 1 | N | North Gate | 1 | 2019-05-01 | A |
| 2 | E | East Gate | 2 | 2020-03-14 | A |
| 3 | W | West Gate | 3 | 2021-09-30 | B |
| 4 | S | South Gate | 4 | 2023-02-11 | B |

### 附库 `verify_b` -> sites.sqlite

| cid(0-based) | 列名 | 类型 | PK |
| --- | --- | --- | --- |
| 0 | partition_id | INTEGER | 1 |
| 1 | partition_code | TEXT | 0 |
| 2 | parent_site_id | INTEGER | 0 |
| 3 | partition_name | TEXT | 0 |
| 4 | zone_code | TEXT | 0 |
| 5 | capacity | INTEGER | 0 |

| src_rowid | partition_id | partition_code | parent_site_id | partition_name | zone_code | capacity |
| --- | --- | --- | --- | --- | --- | --- |
| 101 | 101 | P1 | 1 | Central Station / North Hall | Z-CENTRAL | 60 |
| 102 | 102 | P2 | 1 | Central Station / South Hall | Z-CENTRAL | 40 |
| 201 | 201 | MAIN | 2 | Riverside Depot | Z-RIVER | 40 |

## 库内头条证据查询

### 实际使用的两份版本

SQL:

```sql
SELECT source_code, edition_id, grain, row_count, column_order_json FROM v_run_versions WHERE run_id = (SELECT value FROM task_meta WHERE key='final_run_id')
```

| source_code | edition_id | grain | row_count | column_order_json |
| --- | --- | --- | --- | --- |
| A | A-2.0 | site | 4 | ["region", "site_name", "site_id", "opened_at", "tier"] |
| B | B-2.0 | site_partition | 3 | ["partition_id", "partition_code", "parent_site_id", "partition_name", "zone_code", "capacity"] |

### 每次真正追加的维度

SQL:

```sql
SELECT run_id, target_table, dim_key, action FROM run_append WHERE action='appended' ORDER BY append_id
```

| run_id | target_table | dim_key | action |
| --- | --- | --- | --- |
| RUN-BEFORE_SWAP-20261208014503-6a6d | dim_site | A:1 | appended |
| RUN-BEFORE_SWAP-20261208014503-6a6d | dim_site | A:2 | appended |
| RUN-BEFORE_SWAP-20261208014503-6a6d | dim_site | A:3 | appended |
| RUN-BEFORE_SWAP-20261208014503-6a6d | dim_site | B:1 | appended |
| RUN-BEFORE_SWAP-20261208014503-6a6d | dim_site | B:2 | appended |
| RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | dim_site | A:4 | appended |
| RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | dim_partition | B:1:P1 | appended |
| RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | dim_partition | B:1:P2 | appended |
| RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | dim_partition | B:2:MAIN | appended |

### 待核对引用（未关闭）

SQL:

```sql
SELECT ref_type, subject, confidence FROM v_pending_open ORDER BY ref_id
```

| ref_type | subject | confidence |
| --- | --- | --- |
| cross_source_id_overlap | 来源 A 与 B 的 sites 编号 1 重叠 | high |
| cross_source_id_overlap | 来源 A 与 B 的 sites 编号 2 重叠 | high |
| cross_source_id_overlap | 来源 A 与 B 的 sites 编号 1 重叠 | high |
| cross_source_id_overlap | 来源 A 与 B 的 sites 编号 2 重叠 | high |
| legacy_reorder_misaligned | 事故库 legacy_rowid=6 内容可追但列槽位错位 | medium |
| legacy_reorder_misaligned | 事故库 legacy_rowid=7 内容可追但列槽位错位 | medium |
| legacy_reorder_misaligned | 事故库 legacy_rowid=8 内容可追但列槽位错位 | medium |
| legacy_unresolved | 事故库 legacy_rowid=12 对不回任何真实原行 | high |

### 维度到真实原行的血缘

SQL:

```sql
SELECT dim_table, dim_key, run_id, source_code, edition_id, source_rowid, role FROM lineage ORDER BY lineage_id LIMIT 30
```

| dim_table | dim_key | run_id | source_code | edition_id | source_rowid | role |
| --- | --- | --- | --- | --- | --- | --- |
| dim_site | A:1 | RUN-BEFORE_SWAP-20261208014503-6a6d | A | A-1.0 | 1 | primary |
| dim_site | A:2 | RUN-BEFORE_SWAP-20261208014503-6a6d | A | A-1.0 | 2 | primary |
| dim_site | A:3 | RUN-BEFORE_SWAP-20261208014503-6a6d | A | A-1.0 | 3 | primary |
| dim_site | B:1 | RUN-BEFORE_SWAP-20261208014503-6a6d | B | B-1.0 | 1 | primary |
| dim_site | B:2 | RUN-BEFORE_SWAP-20261208014503-6a6d | B | B-1.0 | 2 | primary |
| dim_site | A:1 | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | A | A-2.0 | 1 | primary |
| dim_site | A:2 | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | A | A-2.0 | 2 | primary |
| dim_site | A:3 | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | A | A-2.0 | 3 | primary |
| dim_site | A:4 | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | A | A-2.0 | 4 | primary |
| dim_partition | B:1:P1 | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | B | B-2.0 | 101 | primary |
| dim_site | B:1 | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | B | B-2.0 | 101 | rollup_component |
| dim_partition | B:1:P2 | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | B | B-2.0 | 102 | primary |
| dim_site | B:1 | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | B | B-2.0 | 102 | rollup_component |
| dim_partition | B:2:MAIN | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | B | B-2.0 | 201 | primary |
| dim_site | B:2 | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | B | B-2.0 | 201 | rollup_component |

## 自动断言

| 检查项 | 结果 | 证据 |
| --- | --- | --- |
| 最终同时重放恰好使用两份实际版本 | PASS | A=A-2.0(site)；B=B-2.0(site_partition) |
| 来源 A 实际版次为列重排的 A-2.0 | PASS | ["region", "site_name", "site_id", "opened_at", "tier"] |
| 来源 B 实际版次为拆分粒度的 B-2.0 | PASS | grain=site_partition, rows=3 |
| 两份来件文件哈希与登记一致 | PASS | file_sha256 全部可复算 |
| 所有来源列都按名字完成映射（无位置猜义） | PASS | 未映射列 0 个 |
| 最终重放真正追加 1 个站点维度(A:4) + 3 个分区维度 | PASS | A:4；B:1:P1；B:1:P2；B:2:MAIN |
| 既有 5 个站点维度仅在证据一致时复用（A1-3 补字段 / B1-2 拆分 rollup 确认） | PASS | A:1:enriched；A:2:enriched；A:3:enriched；B:1:rollup_confirmed；B:2:rollup_confirmed |
| 每个维度行都有至少一条指向真实 rowid 的血缘 | PASS | lineage 15 条 / dim_site 6 / dim_partition 3 |
| 存在可查询的待核对引用（跨源编号重叠 + 事故库对不回行） | PASS | open pending 8 条：cross_source_id_overlap、legacy_reorder_misaligned、legacy_unresolved |
| 事故库 12 行逐行取证完成且包含 none/reorder/exact | PASS | {"exact_tuple": 8, "none": 1, "value_set_reorder": 3} |
| 当前对账指针指向最后一次成功重放 | PASS | RECON-RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 |


**结论：全部断言通过**
