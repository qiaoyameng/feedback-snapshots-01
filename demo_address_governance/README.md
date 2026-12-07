# 旧宽表地址列抽维治理方案（小库可执行）

运行：

```bash
./run.sh      # 建库、两轮治理、打印各阶段决定
./verify.sh   # 合计/事实 ID/外键/快照硬性断言
```

只依赖本机 `sqlite3` 与 `sqlite-utils`（已验证 3.39）。全部脚本在 `sql/` 下，可逐段复跑。

## 治理约束与对应设计

- **原查询继续运行**：旧宽表 `shipment_addr_wide` 结构与数据全程一行不改；旧读者走视图 `v_shipment_legacy`，其定义就是宽表本身的同名列投影，抽取前后结果集不变。
- **实体的验证键**：维度实体是 `addr_dim`，验证键是代理键 `addr_key`（A001/A002…），不是地址文本。约束 `UNIQUE(addr_text, domain_id, source_id)` 允许同文本在不同地址域/来源下并存为不同实体；`norm_text` 只做归一化检索，不参与唯一性。
- **暂不能抽取的行**：缺位置文本的事实（演示中 F003）在链路表标记 `link_status='unextractable'`、`addr_key` 为 NULL，不进暂存、不持外键，但仍是正式事实并出现在 `v_shipment_governed` 中，正式交接不被阻塞。待证据到达时只更新这一行链路。
- **外键化解后到歧义**：宽表不直接挂维表外键，而是经链路表 `shipment_addr_link` 挂**可空**外键 `addr_key REFERENCES addr_dim(addr_key)`（用 `sqlite-utils transform --add-foreign-key` 挂接）。后到证据证明同文本属于另一地址域时，向 `addr_dim` 新增代理键、把链路从 NULL 改指新键，旧决定先追加进 `shipment_addr_link_history`；已生效决定（F001→A001）不被改写。
- **历史快照两处可取**：库内 `shipment_addr_wide_snap` 按 `snap_version` 留存每轮宽表全量镜像；库外 `snapshots/addr_gov_<版本>.db` 用 `sqlite3 .backup` 产出整库文件快照，旧读者可脱离当前库独立打开。
- **切换前后复查**：`sql/07_reconcile.sql` 与 `verify.sh` 对当前宽表和三个快照版本逐版核对行数（4）与金额合计（1000），并核对原事实 ID 集合 `F001..F004` 无丢失、无新增。

## 两轮治理叙事

### T0 基线（R0-baseline，2026-11-25）

宽表 4 行事实；链路表 4 行全部 `addr_key=NULL`：F001/F002/F004 为 `pending`，F003 为 `unextractable`。已登记来源仅 `SRC_REG`。

### R1 只抽已证样本（R1-verified，2026-12-01）

1. `sql/03_r1_stage.sql` 只把 `geo_status='confirmed'` 且有文本的行放入暂存 `stg_r1_addr`——只有 F001；F002 虽与 F001 同文本，但状态 pending，被挡在暂存外。
2. `sqlite-utils extract addr_gov.db stg_r1_addr addr_text --table addr_dim_extract_r1 --fk-column addr_dim_id` 在暂存表上完成文本去重抽维，宽表不参与、不被改。
3. `sql/04_r1_promote.sql` 把抽取结果升格为 `addr_dim` 的 A001（域 `REG-DOMAIN-1`，来源 `SRC_REG`），F001 链路置 `verified`；F002/F004 仍 pending、F003 仍 unextractable。
4. `sqlite-utils transform` 挂接可空外键，随后创建读者视图并产出 R1 文件快照。

### R2 补来源、拆开同文本组（R2-split，2026-12-06）

1. 新来源 `SRC_SUR`（外业调查，trust_tier=survey）先登记进 `source_registry`。
2. 后到证据表明 F002 的“园区路 8 号”属于另一地址域 `SUR-DOMAIN-9`：新增代理键 A002（与 A001 文本完全相同），F004 同批证实为 A003。
3. F002/F004 的 pending 旧决定入历史表，链路改指新键；F001→A001 保持不变，F003 保持 NULL。

## 何时能读到哪个决定

| 时点 | 宽表旧查询 | 维表 addr_dim | 链路外键可读结果 | 快照可读位置 |
|---|---|---|---|---|
| T0 R0-baseline | 4 行原样 | 空 | 全 NULL（3 pending / 1 unextractable） | 快照表 R0 行 + `snapshots/addr_gov_R0-baseline.db` |
| R1-verified | 4 行原样 | 仅 A001 | F001→A001；F002/F004 NULL；F003 NULL | 快照表 R1 行 + `addr_gov_R1-verified.db` |
| R2-split | 4 行原样 | A001/A002/A003 | F001→A001，F002→A002，F004→A003；F003 仍 NULL | 快照表 R2 行 + `addr_gov_R2-split.db` |

历史决定可随时在 `shipment_addr_link_history` 按 `fact_id, decided_run` 复查；例如 F002 能读到 R0 的 NULL/pending 决定（被 R2 取代）与 R2 的 A002 决定两条记录。

## 关键边界

- 外键约束在会话内需要 `PRAGMA foreign_keys=ON` 才强制；`verify.sh` 已验证悬空键被拒、NULL 放行。
- `sqlite-utils transform` 会重建表，依赖该表的视图必须在挂外键之后创建（本方案已按此顺序编排）。
- 维度退役用 `addr_status='retired'` 软处理，不物理删除，保证历史链路始终可解析。
