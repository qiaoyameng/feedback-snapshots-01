# GSB1109-PERSONAL-62848 FTP 日报与周件替代核对报告

- 生成时间：2026-12-08 01:13:36 +0800
- 客户端：仓库内 `lib/net/ftp.rb`（Net::FTP 0.3.9，默认 passive）
- 传输方式：进程内 AF_UNIX 配对回环（真实 Net::FTP 协议栈，沙箱禁 TCP 绑定）
- 场景根（FTP 服务器根目录）：`/Users/guo/Documents/GSB/1109/batches/personal-116-20261208/control/questions/GSB1109-PERSONAL-62848/workspace/scenario/ftp_root`
- 业务窗口：2026-W49 周件覆盖周；报表日期 2026-11-30、2026-12-01、2026-12-02、2026-12-03

## 1. 场景安排（已落地的目录与文件）

按题目要求安排了三类情形，全部为真实文件并经 FTP 实际读取：

- 两个完整日报：`daily/2026-11-30/`（D1）与 `daily/2026-12-03/`（D4），各含 3 站 × 24 小时共 72 行读数与 `collection.json` 采集凭据。
- 一个跨文件分日条目：`2026-12-01`（D2）站点 `S02`（二号站）当日 24 小时被拆在 `..._S02_shard1.csv`（00–11 时，12 行）与 `..._S02_shard2.csv`（12–23 时，12 行）两个周件成员中，须合并校验。
- 一次周件撤回：第一完成版 `weekly/2026-W49/v1` 覆盖 D2、D3；新版 `v2`（2026-12-07 封存）撤去 `2026-12-02`（D3）全部成员，`weekly/CURRENT` 改指 `2026-W49/v2`；D3 回退到采集时原日报。

FTP 根目录清单（19 个文件）：

| FTP 相对路径 | 角色 | 字节 | sha256(前12) |
| --- | --- | ---: | --- |
| `README.txt` | 场景说明 | 768 | `87bedfaf5e79` |
| `daily/2026-11-30/collection.json` | 日报采集凭据（原始归属） | 544 | `5f743dafe4a7` |
| `daily/2026-11-30/daily_report_2026-11-30.csv` | 原始完整日报 CSV | 1588 | `e55109798f39` |
| `daily/2026-12-01/collection.json` | 日报采集凭据（原始归属） | 544 | `a72204e06221` |
| `daily/2026-12-01/daily_report_2026-12-01.csv` | 原始完整日报 CSV | 1588 | `21cb06bb0495` |
| `daily/2026-12-02/collection.json` | 日报采集凭据（原始归属） | 544 | `7f72e0f07d13` |
| `daily/2026-12-02/daily_report_2026-12-02.csv` | 原始完整日报 CSV | 1588 | `ea271c2b6472` |
| `daily/2026-12-03/collection.json` | 日报采集凭据（原始归属） | 544 | `7e4e522debf0` |
| `daily/2026-12-03/daily_report_2026-12-03.csv` | 原始完整日报 CSV | 1587 | `f127c5168a06` |
| `weekly/2026-W49/v1/MANIFEST.json` | 周封清单（成员/哈希/分区） | 2411 | `74bb5d0658f4` |
| `weekly/2026-W49/v1/w49_v1_2026-12-01_S02_shard1.csv` | D2 跨文件分日：S02 分片 1（00–11 时） | 278 | `56424c0450f9` |
| `weekly/2026-W49/v1/w49_v1_2026-12-01_S02_shard2.csv` | D2 跨文件分日：S02 分片 2（12–23 时） | 284 | `389a00702a28` |
| `weekly/2026-W49/v1/w49_v1_2026-12-01_main.csv` | D2 周件主成员（S01+S03） | 1070 | `ffd235497cc9` |
| `weekly/2026-W49/v1/w49_v1_2026-12-02_all.csv` | D3 周件成员（仅 v1；v2 已撤回） | 1588 | `ea271c2b6472` |
| `weekly/2026-W49/v2/MANIFEST.json` | 周封清单（成员/哈希/分区） | 1874 | `e427cd5cf945` |
| `weekly/2026-W49/v2/w49_v2_2026-12-01_S02_shard1.csv` | D2 跨文件分日：S02 分片 1（00–11 时） | 278 | `56424c0450f9` |
| `weekly/2026-W49/v2/w49_v2_2026-12-01_S02_shard2.csv` | D2 跨文件分日：S02 分片 2（12–23 时） | 284 | `389a00702a28` |
| `weekly/2026-W49/v2/w49_v2_2026-12-01_main.csv` | D2 周件主成员（S01+S03） | 1070 | `ffd235497cc9` |
| `weekly/CURRENT` | 当前完成版次指针 | 12 | `b7bcfb6c68b6` |

## 2. 替代范围判定口径（代码执行）

- 以 `LIST` 得到的**实际成员**与 `MANIFEST.json` 声明的路径/字节数交叉核对，不凭清单臆断文件存在。
- 版次取 `weekly/CURRENT` 指针所指且 `status=sealed/completed=true` 的完成版；指针失效时退化为版本号最高的封存版（本次为 v2）。
- 分区粒度为 `日期 → 站点 → 分片`：某日只有在其声明的全部站点-分区成员齐备、SHA-256/字节/行数校验通过、且每站 24 个小时无缺重时，才认定该**完整日期**可被周件替代。
- 未被有效周件完整覆盖的日期，才补取 `daily/<日期>/` 原日报；补取按日期/成员定向读取，不整包拉取（只读缺段）。
- 任何无法证实完整的一日都不删除日报；作业全程不发送 `DELE`/`RMD`，日报只读保留。
- 检出新版撤日时，保留原日报文件与 `collected_at/report_id/sha256` 统计归属，并与上一轮已落账统计做数值连续性核对。

## 3. 实际读取计划（当前 v2 运行，按执行顺序）

| # | FTP 操作 | 对象路径 | 读取量 | 目的与观察 |
| ---: | --- | --- | ---: | --- |
| 1 | `LIST /` | `/` | 3 项 | 发现 FTP 根目录的日报区、周件区与说明文件；file:README.txt, dir:daily, dir:weekly |
| 2 | `PWD` | `/` | — | 确认 FTP 会话当前目录；257 "/" is the current directory |
| 3 | `LIST /weekly` | `/weekly` | 2 项 | 发现周件区的周目录与 CURRENT 完成版次指针；dir:2026-W49, file:CURRENT |
| 4 | `RETR /weekly/CURRENT` | `/weekly/CURRENT` | 12 B | 读取当前生效完成版次指针，确定本次生效版次；CURRENT -> 2026-W49/v2 |
| 5 | `LIST /weekly/2026-W49` | `/weekly/2026-W49` | 2 项 | 列出实际存在的周件版次目录（v1 封存版与 v2 新版）；dir:v1, dir:v2 |
| 6 | `LIST /weekly/2026-W49/v1` | `/weekly/2026-W49/v1` | 5 项 | 核对 v1 实际成员与封存清单；file:MANIFEST.json, file:w49_v1_2026-12-01_S02_shard1.csv, file:w49_v1_2026-12-01_S02_shard2.csv, file:w49_v1_2026-12-01_main.csv, file:w49_v1_2026-12-02_all.csv |
| 7 | `RETR /weekly/2026-W49/v1/MANIFEST.json` | `/weekly/2026-W49/v1/MANIFEST.json` | 2411 B | 读取 v1 完成版次封存清单 |
| 8 | `LIST /weekly/2026-W49/v2` | `/weekly/2026-W49/v2` | 4 项 | 核对 v2 实际成员与封存清单；file:MANIFEST.json, file:w49_v2_2026-12-01_S02_shard1.csv, file:w49_v2_2026-12-01_S02_shard2.csv, file:w49_v2_2026-12-01_main.csv |
| 9 | `RETR /weekly/2026-W49/v2/MANIFEST.json` | `/weekly/2026-W49/v2/MANIFEST.json` | 1874 B | 读取 v2 完成版次封存清单 |
| 10 | `select-version` | `/weekly/2026-W49/v2` | — | 依据实际成员、完成版次与指针确定替代版次；CURRENT 指针指向 2026-W49/v2，且该版 manifest 标记 status=sealed/completed=true |
| 11 | `RETR /weekly/2026-W49/v2/w49_v2_2026-12-01_main.csv` | `/weekly/2026-W49/v2/w49_v2_2026-12-01_main.csv` | 1070 B | 读取周件成员分段以校验并重建分区：w49_v2_2026-12-01_main.csv |
| 12 | `RETR /weekly/2026-W49/v2/w49_v2_2026-12-01_S02_shard1.csv` | `/weekly/2026-W49/v2/w49_v2_2026-12-01_S02_shard1.csv` | 278 B | 读取周件成员分段以校验并重建分区：w49_v2_2026-12-01_S02_shard1.csv |
| 13 | `RETR /weekly/2026-W49/v2/w49_v2_2026-12-01_S02_shard2.csv` | `/weekly/2026-W49/v2/w49_v2_2026-12-01_S02_shard2.csv` | 284 B | 读取周件成员分段以校验并重建分区：w49_v2_2026-12-01_S02_shard2.csv |
| 14 | `LIST /daily` | `/daily` | 4 项 | 列出全部日报日期分区（保留清单审计）；dir:2026-11-30, dir:2026-12-01, dir:2026-12-02, dir:2026-12-03 |
| 15 | `LIST /daily/2026-11-30` | `/daily/2026-11-30` | 2 项 | LIST 审计日报 2026-11-30 的原始文件保留情况（仅目录元数据）；file:collection.json, file:daily_report_2026-11-30.csv |
| 16 | `LIST /daily/2026-12-01` | `/daily/2026-12-01` | 2 项 | LIST 审计日报 2026-12-01 的原始文件保留情况（仅目录元数据）；file:collection.json, file:daily_report_2026-12-01.csv |
| 17 | `LIST /daily/2026-12-02` | `/daily/2026-12-02` | 2 项 | LIST 审计日报 2026-12-02 的原始文件保留情况（仅目录元数据）；file:collection.json, file:daily_report_2026-12-02.csv |
| 18 | `LIST /daily/2026-12-03` | `/daily/2026-12-03` | 2 项 | LIST 审计日报 2026-12-03 的原始文件保留情况（仅目录元数据）；file:collection.json, file:daily_report_2026-12-03.csv |
| 19 | `diff-versions` | `/weekly/2026-W49/v2` | — | 比对上一完成版次与新版实际成员，识别被撤去日期；撤去日期=2026-12-02 |
| 20 | `RETR /daily/2026-11-30/collection.json` | `/daily/2026-11-30/collection.json` | 544 B | 读取 2026-11-30 原日报采集凭据 collection.json |
| 21 | `RETR /daily/2026-11-30/daily_report_2026-11-30.csv` | `/daily/2026-11-30/daily_report_2026-11-30.csv` | 1588 B | 补取 2026-11-30 未被周件覆盖的原始日报（只读该日缺段） |
| 22 | `RETR /daily/2026-12-02/collection.json` | `/daily/2026-12-02/collection.json` | 544 B | 读取 2026-12-02 原日报采集凭据 collection.json |
| 23 | `RETR /daily/2026-12-02/daily_report_2026-12-02.csv` | `/daily/2026-12-02/daily_report_2026-12-02.csv` | 1588 B | 补取 2026-12-02 未被周件覆盖的原始日报（只读该日缺段） |
| 24 | `RETR /daily/2026-12-03/collection.json` | `/daily/2026-12-03/collection.json` | 544 B | 读取 2026-12-03 原日报采集凭据 collection.json |
| 25 | `RETR /daily/2026-12-03/daily_report_2026-12-03.csv` | `/daily/2026-12-03/daily_report_2026-12-03.csv` | 1587 B | 补取 2026-12-03 未被周件覆盖的原始日报（只读该日缺段） |
| 26 | `withdrawal-revert` | `/daily/2026-12-02` | — | 周件撤回 2026-12-02：验证原日报完整后回退统计归属；原日报 DAILY-2026-12-02 collected_at=2026-12-02T18:05:41+08:00；数值连续性=true |

完整 FTP 协议收发记录（含 `USER/PASS/TYPE/PASV/LIST/RETR` 与应答码）见 `scenario/work/ftp_transcript_current.log`；结构化计划见 `scenario/work/read_plan_current.json`。
阶段一（v1 当时）的读取计划见 `scenario/work/phase1/read_plan.json` 与 `scenario/work/phase1/ftp_transcript.log`。

## 4. 周件撤回与回退处理

- 上一生效版次：`v1`（`/weekly/2026-W49/v1`，封存于 2026-12-06T20:10:00+08:00）。
- 当前生效版次：`v2`（封存于 2026-12-07T16:40:00+08:00，CURRENT 指针指向 2026-W49/v2，且该版 manifest 标记 status=sealed/completed=true）。
- 版次覆盖对比：v1 覆盖 2026-12-01、2026-12-02；v2 覆盖 2026-12-01；清单声明撤去 2026-12-02；状态比对确认撤去日期：**2026-12-02**。
- 新版说明：新版完成版次撤去 2026-12-02 全部周件分区；该日报表回退到采集时落地的原始日报。

### 撤回日 2026-12-02 的回退

- 原周件归属：`v1` 成员 `w49_v1_2026-12-02_all.csv`。
- 恢复的原日报：`/daily/2026-12-02/daily_report_2026-12-02.csv`（`DAILY-2026-12-02`，采集时间 `2026-12-02T18:05:41+08:00`，sha256 `ea271c2b6472681e…`，完整性 collection.json 哈希/行数/站点小时覆盖全部通过）。
- 数值连续性核对（阶段一 v1 周件统计 vs 当时原日报重新统计）：**完全一致**。

| 站点 | v1 周件已落账 kWh | 回退后原日报 kWh |
| --- | ---: | ---: |
| S01 一号站 | 3309 | 3309 |
| S02 二号站 | 2433 | 2433 |
| S03 三号站 | 3941 | 3941 |

- 处置：保留原始日报文件与其采集时统计归属；报表来源由周件 v1 回退到采集当日原日报。

## 5. 当前每天的统计（v2 生效后的报表口径）

| 日期 | 最终来源 | 站点 | 记录数（小时点） | 电量合计 kWh |
| --- | --- | --- | ---: | ---: |
| 2026-11-30 | 原始日报 | S01 一号站 | 24 | 3301 |
| 2026-11-30 | 原始日报 | S02 二号站 | 24 | 2425 |
| 2026-11-30 | 原始日报 | S03 三号站 | 24 | 4015 |
| 2026-12-01 | 周件 v2 合并分段 | S01 一号站 | 24 | 3305 |
| 2026-12-01 | 周件 v2 合并分段 | S02 二号站 | 24 | 2511 |
| 2026-12-01 | 周件 v2 合并分段 | S03 三号站 | 24 | 3978 |
| 2026-12-02 | 原始日报 | S01 一号站 | 24 | 3309 |
| 2026-12-02 | 原始日报 | S02 二号站 | 24 | 2433 |
| 2026-12-02 | 原始日报 | S03 三号站 | 24 | 3941 |
| 2026-12-03 | 原始日报 | S01 一号站 | 24 | 3354 |
| 2026-12-03 | 原始日报 | S02 二号站 | 24 | 2396 |
| 2026-12-03 | 原始日报 | S03 三号站 | 24 | 3986 |

每日合计：

| 日期 | 来源构成 | 记录数 | kWh |
| --- | --- | ---: | ---: |
| 2026-11-30 | daily:2026-11-30 | 72 | 9741 |
| 2026-12-01 | weekly:v2 | 72 | 9794 |
| 2026-12-02 | daily:2026-12-02 | 72 | 9683 |
| 2026-12-03 | daily:2026-12-03 | 72 | 9736 |

- 窗口总计：288 条小时记录，38954 kWh。

## 6. 每日统计归属与日报保留台账

| 日期 | 最终来源 | 归属标识 | 完整性 |
| --- | --- | --- | --- |
| 2026-11-30 | daily | DAILY-2026-11-30 @ 2026-11-30T18:05:07+08:00 | 通过 |
| 2026-12-01 | weekly | v2 / 3 个成员 | 通过 |
| 2026-12-02 | daily | DAILY-2026-12-02 @ 2026-12-02T18:05:41+08:00 | 通过 |
| 2026-12-03 | daily | DAILY-2026-12-03 @ 2026-12-03T18:04:55+08:00 | 通过 |

日报文件保留台账（FTP 实际 LIST 审计，全部 `deleted=false`）：

| 日报路径 | 字节 | 当前报表使用 | 状态 |
| --- | ---: | --- | --- |
| `/daily/2026-11-30/collection.json` | 544 | 是 | 保留未删除 |
| `/daily/2026-11-30/daily_report_2026-11-30.csv` | 1588 | 是 | 保留未删除 |
| `/daily/2026-12-01/collection.json` | 544 | 否（保留备用/周件在替代） | 保留未删除 |
| `/daily/2026-12-01/daily_report_2026-12-01.csv` | 1588 | 否（保留备用/周件在替代） | 保留未删除 |
| `/daily/2026-12-02/collection.json` | 544 | 是 | 保留未删除 |
| `/daily/2026-12-02/daily_report_2026-12-02.csv` | 1588 | 是 | 保留未删除 |
| `/daily/2026-12-03/collection.json` | 544 | 是 | 保留未删除 |
| `/daily/2026-12-03/daily_report_2026-12-03.csv` | 1587 | 是 | 保留未删除 |

## 7. 使用的目录和文件

**FTP 侧（服务器根 = 工作区 `scenario/ftp_root/`，经 FTP 命令访问的虚拟路径）**

- `/README.txt`：场景说明。
- `/daily/2026-11-30/`、`/daily/2026-12-01/`、`/daily/2026-12-02/`、`/daily/2026-12-03/`：各含 `daily_report_<date>.csv` 与 `collection.json`。
- `/weekly/CURRENT`：完成版次指针（当前 `2026-W49/v2`）。
- `/weekly/2026-W49/v1/`：`MANIFEST.json` + 4 个成员（D2 主文件 + S02 两分片 + D3 全日文件）。
- `/weekly/2026-W49/v2/`：`MANIFEST.json` + 3 个成员（D2 主文件 + S02 两分片；无 D3）。

**本地实现与产物（工作区 `scenario/`）**

- `scenario/lib/gsb_recon/dataset.rb`：确定性数据与固件生成。
- `scenario/lib/gsb_recon/ftp_server.rb`：标准 FTP 服务端会话（TCP 与回环共用）。
- `scenario/lib/gsb_recon/loopback.rb`：沙箱无 TCP 绑定权限时的 UNIX 配对回环传输。
- `scenario/lib/gsb_recon/reconciler.rb`：发现、校验、替代范围、撤回与统计引擎。
- `scenario/bin/build_fixture.rb`：重建场景（`v1` / `v2` 阶段）。
- `scenario/bin/ftp_fixture_server.rb`：真实 TCP FTP 服务入口。
- `scenario/bin/run_demo.rb`：两阶段编排并生成本报告。
- `scenario/work/state.json`：跨运行已落账状态（v1 应用范围 → v2 撤回检测）。
- `scenario/work/read_plan_current.json`、`scenario/work/result_current.json`、`scenario/work/stats_current.csv`：当前运行结构化结果。
- `scenario/work/ftp_transcript_current.log`：当前运行完整 FTP 协议记录。
- `scenario/work/phase1/`：v1 当时运行的计划、结果与协议记录。

## 8. 复现方式

当前受限沙箱（禁止 TCP 绑定/连接）下使用进程内回环，仍由仓库真实 `Net::FTP` 执行全部协议：

```sh
cd <workspace>
ruby -Ilib scenario/bin/run_demo.rb --transport loopback
```

在允许本地 TCP 的普通环境中，可启动真实 FTP 服务并用 TCP 客户端复现同一结果：

```sh
ruby scenario/bin/build_fixture.rb v2
ruby scenario/bin/ftp_fixture_server.rb --port 2121 &
ruby -Ilib scenario/bin/run_demo.rb --transport tcp --port 2121
```

## 附录 A. 阶段一（v1 首次封存）当时统计

v1 生效时替代范围为 2026-12-01、2026-12-02；D1/D4 取日报，D3 当时取 v1 周件。窗口总计 288 条记录、38954 kWh。

| 日期 | 来源 | 记录数 | kWh |
| --- | --- | ---: | ---: |
| 2026-11-30 | daily | 72 | 9741 |
| 2026-12-01 | weekly | 72 | 9794 |
| 2026-12-02 | weekly | 72 | 9683 |
| 2026-12-03 | daily | 72 | 9736 |

## 附录 B. 校验与安全结论

- 所有被读取的周件成员 SHA-256、字节数、CSV 行数均与封存清单一致。
- S02 在 D2 的两个分片合并后为连续 24 小时、24 行，分片序号 1/2 齐备。
- v2 撤去 D3 后，D3 原日报哈希/行数/站点覆盖校验通过，统计与 v1 周件落账值逐站一致。
- 全部 8 个日报文件（4 日 × CSV+凭据）在两次运行后均仍存在于 FTP 根，无任何删除操作。
- 引擎对未证实完整的日期保留日报并标记 `unverified`/告警，不会删除日报。

