# WAL 离线报表构建诊断

值班现象：写者“先开写入事务建目标表 → 分批装载 → 标记可发布”，但有人**看见了目标表却查不到新数据**。
本目录用两个真实 SQLite 连接（两个独立 `SqliteDatabase` 句柄指向同一个 WAL 文件）把三种可能原因分开复现，并在最后用全新 OS 进程重开库，验证哪些阶段真正落盘、能否接续。

## 运行

```bash
.venv/bin/python diagnostics/wal_report_diagnostic.py
```

产物（都在 `diagnostics/out/`）：

- `s1.db` / `s2.db` / `s3.db`：三个场景各自独立的 WAL 库（配套 `-wal`、`-shm`），每个库起点都是“已发布 v1，3 行”。
- `s1_snapshot.jsonl` / `s2_uncommitted.jsonl` / `s3_load_failed.jsonl`：逐条证据，含两个连接的查询、`BEGIN/COMMIT/ROLLBACK` 边界、实际表清单、各表行数、`report_versions` 标记、`build_phases` 阶段记录、连接是否在事务中（`in_transaction`）。
- `summary.json`：版本信息与三个库的进程重开探针结果。
- `run.log`：同一次运行的人类可读输出。

## 数据模型与阶段记录

- `report_versions`：版本发布标记。对外查询只认 `status='published'` 的最大版本。
- `data_vN`：每个版本一份独立数据表，构建期作为暂存目标。
- `build_phases`：`staging_ddl`（建表）、`data_load`（分批装载）、`publish`（翻标记）三阶段，只在**随事务提交后**才会留存。

对外“此刻读到哪个已完成版”的查询（每次都在一个新的短事务里执行）：

```sql
SELECT version FROM report_versions
WHERE status='published' ORDER BY version DESC LIMIT 1;
```

脚本里每个快照（`snapshot()`）都同时记录该查询结果 `published_version/served_version`、可见表和行数，因此每条证据都能说明该连接此刻对外会服务哪个版本。

## 三种情况的判别矩阵

用一个**全新读事务**观察（排除读者自身老快照干扰）：

| 观察点 | S1 读者持老快照 | S2 写者未提交 | S3 建表已提交、装载失败 |
|---|---|---|---|
| 新事务里 `sqlite_master` 有 `data_v2` | 有 | 无（DDL 也在未提交事务内） | 有 |
| `data_v2` 行数 | 满载（4） | 表不存在 | 0 |
| `report_versions` 里 v2 | `published` | 无 | 无 |
| `build_phases` 里 v2 | 三阶段齐全 | 完全无 v2 记录 | 仅 `staging_ddl=committed` |
| 写者连接 `in_transaction` | 提交后为 False | True（事务挂着） | phase B 回滚后为 False |
| 进程重开后 v2 | 保留且已发布 | 彻底消失 | 空表保留，无数据无标记 |

## 场景 S1：读者仍持有老快照（`scenario_snapshot`）

流程：读者先 `BEGIN` 并读到 v1（seq03–04）；写者在另一连接完成 v2 并两次 `COMMIT`（seq07 装载、seq08 翻标记，`published=2`）；读者在**同一事务**重查，再 `COMMIT` 退出后开新事务重读。

证据与排除：

- seq09：读者未退出原事务重查，`served_version=1`、`sees_data_v2=False`。WAL 下读事务锁定的是首次读时的快照，写者提交不会推进它。
- seq11–13：读者 `COMMIT` 结束旧事务、再开新事务后，立刻 `served_version=2`、`data_v2=4` 行。
- 排除“写者未提交”：seq07/08 有明确 `COMMIT`，写者自身与随后的新事务都能读到 v2，数据确已落盘。
- 排除“装载失败”：`data_v2` 有 4 行、`build_phases` 三阶段齐、标记为 `published`。
- 重开探针：新进程 `published_version=2`、`data_v2=4`，证明提交已持久化，与连接快照无关。

结论：读者查不到新件只是因为事务没结束；让其结束当前事务或重连即可，不需要任何重建。

## 场景 S2：写者还未提交（`scenario_uncommitted`）

流程：写者 `BEGIN` 后建 `data_v2`、插 2 行、写 staging 标记，但**事务一直挂着**；读者每次都用**全新事务**查询（`fresh_reader_read()`，证据里 `reader_txn_was_fresh=True`）；最后写者 `ROLLBACK`。

证据与排除：

- seq06：写者在自己未提交事务内能看到 `data_v2`（2 行）。
- seq08–10：读者用全新事务仍只服务 v1，表清单里**没有 `data_v2`**。
- seq11 写者 `ROLLBACK`，seq13–15 读者再查依旧无 `data_v2`，`build_phases` 无任何 v2 行——自始至终没有任何 v2 内容提交。
- 排除“读者老快照”：读者事务是查询前新开的，且回滚后新事务仍看不到，与快照年龄无关。
- 排除“建表已提交但装载失败（S3）”：S3 里建表是独立提交的，新连接能在 `sqlite_master` 看到空 `data_v2`；这里连 DDL 都在未提交事务内，回滚后表整体不存在。这是 S2 与 S3 的硬分界。

结论：写者连接 `in_transaction=True` 且无任何 v2 阶段记录时，属于未提交；等待其 `COMMIT`，若 `ROLLBACK` 则全部作废。

## 场景 S3：建表已提交，但装载失败回滚（`scenario_load_failed`）

流程：phase A 单独事务建空 `data_v2` 并 `COMMIT`；phase B 新事务分批装载，批 1 插 3 行（未提交），批 2 故意用重复主键触发 `UNIQUE constraint failed: data_v2.id`，随后 `ROLLBACK`。

证据与排除：

- seq03：phase A `COMMIT` 后 `data_v2` 存在但 0 行；seq04–05 独立读者新事务也看到这张空表，`published` 仍为 1。
- seq07：phase B 内批 1 的 3 行只有写者自己可见；seq08 约束错误；seq09 `ROLLBACK`。
- seq10：回滚后写者视角 `data_v2` 仍在但回到 0 行；`build_phases` 中 v2 **只剩 `staging_ddl=committed`**，批 1 写的 `data_load` 行随事务一起消失；`report_versions` 无 v2。
- seq11–12：独立读者新事务确认完全相同的形态。
- 排除“读者老快照”：读者是在 phase A 提交之后新开的事务，看到的就是最新已提交状态，仍是空表 + v1。
- 排除“写者未提交（S2）”：phase A 确有 `COMMIT`，新连接乃至重开进程都能看到 `data_v2` 和 `staging_ddl` 阶段记录；失败并回滚的仅 phase B。
- 重开探针：新进程下 `data_v2` 仍在且 0 行、`build_phases` 仅 `staging_ddl`、`published_version=1`。

结论：值班看到“目标表存在但查不到新件”最贴合本场景——DDL 已提交所以表可见，装载事务回滚所以一行数据都没有，标记也从未翻到 v2。

## 进程重开后的接续策略

重开探针（`reopen_in_new_process()`，子进程 PID 与父进程不同）证明：**只有带 `committed` 阶段记录的工作能跨进程存活**，事务内回滚的行不留任何痕迹。

- S3（仅 `staging_ddl` 已提交）：重启后**复用空的 `data_v2`，跳过建表，从 `data_load` 重来**。因装载事务已回滚、暂存表为空，可直接重新插入；`data_load` 与 `publish` 必须在确认成功后重新走一遍。
- S2（无任何 v2 提交）：无可复用阶段，重启后从 `staging_ddl` 整体重建。
- S1（三阶段均已提交）：无需任何重做，v2 已具备发布条件。
- 通用规则：启动时读 `build_phases`，找到目标版本最后一个 `committed` 阶段，从下一阶段接续；`publish` 仅在 `data_load` 已提交且行数与预期一致后，作为单条标记更新提交。

## 对外什么时候可以切到 v2

必须同时满足：

1. 装载事务已 `COMMIT`，且新事务里 `SELECT COUNT(*) FROM data_v2` 等于预期行数；
2. 翻标记事务已 `COMMIT`，新事务执行对外发布查询返回 `published_version=2`；
3. 长生命周期的读者连接结束当前事务或重连——否则它继续停留在旧 WAL 快照上服务 v1（见 S1 seq09 与 seq12 的对比）。

满足前两条后，新连接/新进程会立即读到 v2；旧连接只有在退出当前读事务后才会切换。
