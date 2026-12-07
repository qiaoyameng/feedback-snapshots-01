# GSB1109-PERSONAL-62853 换版重放对账报告

生成时间（UTC）：2026-12-07T17:45:03+00:00  
最终同时重放 run：`RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8`  
硬性证据检查：**全部通过**

## 1. 实际使用的两份版本（sqlite-utils 附库核实）

| run | 来源 | 版次 | 粒度 | 行数 | 文件 | file_sha256(前12) | 列顺序 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| BEFORE_SWAP | A | A-1.0 | site | 3 | sites-v1.sqlite | fda4f0c2b5b1 | ["site_id", "site_name", "region", "opened_at"] |
| BEFORE_SWAP | B | B-1.0 | site | 2 | sites-v1.sqlite | d90c453cfb8a | ["id", "site", "zone", "capacity"] |
| SIMULTANEOUS_REPLAY | A | A-2.0 | site | 4 | sites.sqlite | 67305d725e3f | ["region", "site_name", "site_id", "opened_at", "tier"] |
| SIMULTANEOUS_REPLAY | B | B-2.0 | site_partition | 3 | sites.sqlite | 7817e806ebdb | ["partition_id", "partition_code", "parent_site_id", "partition_name", "zone_code", "capacity"] |

## 2. 列映射（按列名/别名，附 PRAGMA table_info 实际序位）

| run | 来源 | 原序位(1-based) | 原列名 | 类型 | 规范字段 | 映射方式 | 序位变化证据 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| RUN-BEFORE_SWAP-20261208014503-6a6d | A | 1 | site_id | INTEGER | site_key | name_alias_dictionary | — |
| RUN-BEFORE_SWAP-20261208014503-6a6d | A | 2 | site_name | TEXT | site_name | canonical_name | — |
| RUN-BEFORE_SWAP-20261208014503-6a6d | A | 3 | region | TEXT | region | canonical_name | — |
| RUN-BEFORE_SWAP-20261208014503-6a6d | A | 4 | opened_at | TEXT | opened_at | canonical_name | — |
| RUN-BEFORE_SWAP-20261208014503-6a6d | B | 1 | id | INTEGER | site_key | name_alias_dictionary | — |
| RUN-BEFORE_SWAP-20261208014503-6a6d | B | 2 | site | TEXT | site_name | name_alias_dictionary | — |
| RUN-BEFORE_SWAP-20261208014503-6a6d | B | 3 | zone | TEXT | region | name_alias_dictionary | — |
| RUN-BEFORE_SWAP-20261208014503-6a6d | B | 4 | capacity | INTEGER | capacity | canonical_name | — |
| RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | A | 1 | region | TEXT | region | canonical_name | 列序 3 -> 1（delta -2） |
| RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | A | 2 | site_name | TEXT | site_name | canonical_name | 列序 2 -> 2（delta +0） |
| RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | A | 3 | site_id | INTEGER | site_key | name_alias_dictionary | 列序 1 -> 3（delta +2） |
| RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | A | 4 | opened_at | TEXT | opened_at | canonical_name | 列序 4 -> 4（delta +0） |
| RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | A | 5 | tier | TEXT | tier | canonical_name | 本版新增列 |
| RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | B | 1 | partition_id | INTEGER | partition_key | name_alias_dictionary | 本版新增列 |
| RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | B | 2 | partition_code | TEXT | partition_code | canonical_name | 本版新增列 |
| RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | B | 3 | parent_site_id | INTEGER | parent_site_id | canonical_name | 本版新增列 |
| RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | B | 4 | partition_name | TEXT | partition_name | canonical_name | 本版新增列 |
| RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | B | 5 | zone_code | TEXT | zone_code | canonical_name | 本版新增列 |
| RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | B | 6 | capacity | INTEGER | capacity | canonical_name | 列序 4 -> 6（delta +2） |

## 3. 每次真正追加的维度

| run | 目标表 | 维度键 | 动作 | 说明 |
| --- | --- | --- | --- | --- |
| RUN-BEFORE_SWAP-20261208014503-6a6d | dim_site | A:1 | appended | 新维度 A 站点 1（North Gate） |
| RUN-BEFORE_SWAP-20261208014503-6a6d | dim_site | A:2 | appended | 新维度 A 站点 2（East Gate） |
| RUN-BEFORE_SWAP-20261208014503-6a6d | dim_site | A:3 | appended | 新维度 A 站点 3（West Gate） |
| RUN-BEFORE_SWAP-20261208014503-6a6d | dim_site | B:1 | appended | 新维度 B 站点 1（Central Station） |
| RUN-BEFORE_SWAP-20261208014503-6a6d | dim_site | B:2 | appended | 新维度 B 站点 2（Riverside Depot） |
| RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | dim_site | A:1 | enriched | 核心属性一致（site_name, region, opened_at），补入新字段 ['tier'] |
| RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | dim_site | A:2 | enriched | 核心属性一致（site_name, region, opened_at），补入新字段 ['tier'] |
| RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | dim_site | A:3 | enriched | 核心属性一致（site_name, region, opened_at），补入新字段 ['tier'] |
| RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | dim_site | A:4 | appended | 新维度 A 站点 4（South Gate） |
| RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | dim_partition | B:1:P1 | appended | 新分区维度 B:1:P1（Central Station / North Hall，容量 60） |
| RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | dim_partition | B:1:P2 | appended | 新分区维度 B:1:P2（Central Station / South Hall，容量 40） |
| RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | dim_partition | B:2:MAIN | appended | 新分区维度 B:2:MAIN（Riverside Depot，容量 40） |
| RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | dim_site | B:1 | rollup_confirmed | 分区 rollup 证据认同既有父站点维度（不新增、不覆盖） |
| RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | dim_site | B:2 | rollup_confirmed | 分区 rollup 证据认同既有父站点维度（不新增、不覆盖） |

## 4. 规范维度现状

### dim_site（站点粒度，自然键 source_code:source_site_id）

| dim_key | source_code | source_site_id | site_name | region | opened_at | tier | capacity | partition_capacity_sum | first_run_id | last_verified_run_id |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| A:1 | A | 1 | North Gate | N | 2019-05-01 | A |  |  | RUN-BEFORE_SWAP-20261208014503-6a6d | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 |
| A:2 | A | 2 | East Gate | E | 2020-03-14 | A |  |  | RUN-BEFORE_SWAP-20261208014503-6a6d | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 |
| A:3 | A | 3 | West Gate | W | 2021-09-30 | B |  |  | RUN-BEFORE_SWAP-20261208014503-6a6d | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 |
| A:4 | A | 4 | South Gate | S | 2023-02-11 | B |  |  | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 |
| B:1 | B | 1 | Central Station | Z-CENTRAL |  |  | 100 | 100 | RUN-BEFORE_SWAP-20261208014503-6a6d | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 |
| B:2 | B | 2 | Riverside Depot | Z-RIVER |  |  | 40 | 40 | RUN-BEFORE_SWAP-20261208014503-6a6d | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 |

### dim_partition（B-2.0 拆分分区粒度）

| dim_key | source_partition_id | parent_site_key | partition_code | partition_name | zone_code | capacity |
| --- | --- | --- | --- | --- | --- | --- |
| B:1:P1 | 101 | B:1 | P1 | Central Station / North Hall | Z-CENTRAL | 60 |
| B:1:P2 | 102 | B:1 | P2 | Central Station / South Hall | Z-CENTRAL | 40 |
| B:2:MAIN | 201 | B:2 | MAIN | Riverside Depot | Z-RIVER | 40 |

## 5. 待核对引用（pending_ref）

| ref_id | run | 类型 | 对象 | 状态 | 置信 | 说明 |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | RUN-BEFORE_SWAP-20261208014503-6a6d | cross_source_id_overlap | 来源 A 与 B 的 sites 编号 1 重叠 | open | high | 证据足以确认编号碰撞；不足以确认实体同一，故不合并维度 |
| 2 | RUN-BEFORE_SWAP-20261208014503-6a6d | cross_source_id_overlap | 来源 A 与 B 的 sites 编号 2 重叠 | open | high | 证据足以确认编号碰撞；不足以确认实体同一，故不合并维度 |
| 3 | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | cross_source_id_overlap | 来源 A 与 B 的 sites 编号 1 重叠 | open | high | 证据足以确认编号碰撞；不足以确认实体同一，故不合并维度 |
| 4 | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | cross_source_id_overlap | 来源 A 与 B 的 sites 编号 2 重叠 | open | high | 证据足以确认编号碰撞；不足以确认实体同一，故不合并维度 |
| 5 | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | legacy_reorder_misaligned | 事故库 legacy_rowid=6 内容可追但列槽位错位 | open | medium | 值集合与新版一致但顺序符合旧列序（换版窗口缓存映射）；语义槽位需人工核对 |
| 6 | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | legacy_reorder_misaligned | 事故库 legacy_rowid=7 内容可追但列槽位错位 | open | medium | 值集合与新版一致但顺序符合旧列序（换版窗口缓存映射）；语义槽位需人工核对 |
| 7 | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | legacy_reorder_misaligned | 事故库 legacy_rowid=8 内容可追但列槽位错位 | open | medium | 值集合与新版一致但顺序符合旧列序（换版窗口缓存映射）；语义槽位需人工核对 |
| 8 | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | legacy_unresolved | 事故库 legacy_rowid=12 对不回任何真实原行 | open | high | 旧非原子导入留下的无来源行，需人工核对后隔离或补证 |

## 6. 事故同名库逐行取证（legacy_trace）

| legacy_rowid | 作业标签 | 判定 | 追到来源 | 原始值 |
| --- | --- | --- | --- | --- |
| 1 | legacy-job-01@A-1.0 | exact_tuple | A / A-1.0 / rowid 1 | ["1", "North Gate", "N", "2019-05-01", null, null] |
| 2 | legacy-job-01@A-1.0 | exact_tuple | A / A-1.0 / rowid 2 | ["2", "East Gate", "E", "2020-03-14", null, null] |
| 3 | legacy-job-01@A-1.0 | exact_tuple | A / A-1.0 / rowid 3 | ["3", "West Gate", "W", "2021-09-30", null, null] |
| 4 | legacy-job-02@B-1.0 | exact_tuple | B / B-1.0 / rowid 1 | ["1", "Central Station", "Z-CENTRAL", "100", null, null] |
| 5 | legacy-job-02@B-1.0 | exact_tuple | B / B-1.0 / rowid 2 | ["2", "Riverside Depot", "Z-RIVER", "40", null, null] |
| 6 | legacy-job-03@A-2.0(cached-A-1.0-layout) | value_set_reorder | A / A-2.0 / rowid 1 | ["1", "North Gate", "N", "2019-05-01", "A", null] |
| 7 | legacy-job-03@A-2.0(cached-A-1.0-layout) | value_set_reorder | A / A-2.0 / rowid 2 | ["2", "East Gate", "E", "2020-03-14", "A", null] |
| 8 | legacy-job-03@A-2.0(cached-A-1.0-layout) | value_set_reorder | A / A-2.0 / rowid 3 | ["3", "West Gate", "W", "2021-09-30", "B", null] |
| 9 | legacy-job-04@B-2.0 | exact_tuple | B / B-2.0 / rowid 101 | ["101", "P1", "1", "Central Station / North Hall", "Z-CENTRAL", "60"] |
| 10 | legacy-job-04@B-2.0 | exact_tuple | B / B-2.0 / rowid 102 | ["102", "P2", "1", "Central Station / South Hall", "Z-CENTRAL", "40"] |
| 11 | legacy-job-04@B-2.0 | exact_tuple | B / B-2.0 / rowid 201 | ["201", "MAIN", "2", "Riverside Depot", "Z-RIVER", "40"] |
| 12 | legacy-job-05@partial-unknown | none | ? / ? / rowid — | ["77", "Ghost Yard", "Z-UNKNOWN", "9", null, null] |

## 7. 血缘：维度 -> 真实原行

| 维度表 | 维度键 | run | 来源 | 版次 | 真实 rowid | 角色 | 原行值 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| dim_site | A:1 | RUN-BEFORE_SWAP-20261208014503-6a6d | A | A-1.0 | 1 | primary | {"opened_at": "2019-05-01", "region": "N", "site_id": 1, "site_name": "North Gate"} |
| dim_site | A:2 | RUN-BEFORE_SWAP-20261208014503-6a6d | A | A-1.0 | 2 | primary | {"opened_at": "2020-03-14", "region": "E", "site_id": 2, "site_name": "East Gate"} |
| dim_site | A:3 | RUN-BEFORE_SWAP-20261208014503-6a6d | A | A-1.0 | 3 | primary | {"opened_at": "2021-09-30", "region": "W", "site_id": 3, "site_name": "West Gate"} |
| dim_site | B:1 | RUN-BEFORE_SWAP-20261208014503-6a6d | B | B-1.0 | 1 | primary | {"capacity": 100, "id": 1, "site": "Central Station", "zone": "Z-CENTRAL"} |
| dim_site | B:2 | RUN-BEFORE_SWAP-20261208014503-6a6d | B | B-1.0 | 2 | primary | {"capacity": 40, "id": 2, "site": "Riverside Depot", "zone": "Z-RIVER"} |
| dim_site | A:1 | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | A | A-2.0 | 1 | primary | {"opened_at": "2019-05-01", "region": "N", "site_id": 1, "site_name": "North Gate", "tier": "A"} |
| dim_site | A:2 | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | A | A-2.0 | 2 | primary | {"opened_at": "2020-03-14", "region": "E", "site_id": 2, "site_name": "East Gate", "tier": "A"} |
| dim_site | A:3 | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | A | A-2.0 | 3 | primary | {"opened_at": "2021-09-30", "region": "W", "site_id": 3, "site_name": "West Gate", "tier": "B"} |
| dim_site | A:4 | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | A | A-2.0 | 4 | primary | {"opened_at": "2023-02-11", "region": "S", "site_id": 4, "site_name": "South Gate", "tier": "B"} |
| dim_partition | B:1:P1 | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | B | B-2.0 | 101 | primary | {"capacity": 60, "parent_site_id": 1, "partition_code": "P1", "partition_id": 101, "partition_name": "Central Station / North Hall", "zone_code": "Z-CENTRAL"} |
| dim_site | B:1 | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | B | B-2.0 | 101 | rollup_component | {"capacity": 60, "parent_site_id": 1, "partition_code": "P1", "partition_key": 101, "partition_name": "Central Station / North Hall", "zone_code": "Z-CENTRAL"} |
| dim_partition | B:1:P2 | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | B | B-2.0 | 102 | primary | {"capacity": 40, "parent_site_id": 1, "partition_code": "P2", "partition_id": 102, "partition_name": "Central Station / South Hall", "zone_code": "Z-CENTRAL"} |
| dim_site | B:1 | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | B | B-2.0 | 102 | rollup_component | {"capacity": 40, "parent_site_id": 1, "partition_code": "P2", "partition_key": 102, "partition_name": "Central Station / South Hall", "zone_code": "Z-CENTRAL"} |
| dim_partition | B:2:MAIN | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | B | B-2.0 | 201 | primary | {"capacity": 40, "parent_site_id": 2, "partition_code": "MAIN", "partition_id": 201, "partition_name": "Riverside Depot", "zone_code": "Z-RIVER"} |
| dim_site | B:2 | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | B | B-2.0 | 201 | rollup_component | {"capacity": 40, "parent_site_id": 2, "partition_code": "MAIN", "partition_key": 201, "partition_name": "Riverside Depot", "zone_code": "Z-RIVER"} |

## 8. 对账版本指针（部分失败不覆盖上次对账）

| recon_id | run | phase | 状态 | dim_site | dim_partition | open_pending | lineage | checksum(前12) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| RECON-RUN-BEFORE_SWAP-20261208014503-6a6d | RUN-BEFORE_SWAP-20261208014503-6a6d | before_swap | committed | 5 | 0 | 2 | 5 | 1748f16fd319 |
| RECON-RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8 | simultaneous_replay | committed | 6 | 3 | 8 | 15 | 0de903cb2122 |


当前指针：`RECON-RUN-SIMULTANEOUS_REPLAY-20261208014503-25c8`

## 9. 证据检查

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

