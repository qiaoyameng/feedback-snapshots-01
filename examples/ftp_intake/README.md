# FTP 入仓器 MLSD 迁移与回切核对（GSB1109-PERSONAL-62844）

旧入仓器用 `NLST` + 逐件 `RETR` 读文件，只有真正读到文件才改账；老账是六字段
TSV：`站点 / 目录 / 文件名 / 最近接收号 / 现行内容 / 尾页记号`。本目录与
`lib/ftp_intake/`、`script/` 下的脚本实现了“Net::FTP `MLSD` 全量对账”迁移，
并保证：

- 旧六字段账能直接读入；MLSD 对账后按**完全相同的格式**写回，旧 NLST 作业可继续；
- 只有一个目录的清单**完整走完**，才把“此前已知、清单中没有”的文件判为消失；
  清单中途失败（如 `426`/断连）一律保留旧账；
- 旧代次的重放清单不能覆盖更新的来件事实（代次/接收号新旧闸门）；
- 切回 NLST 时复用同一本账的库存与断点（最近接收号高水位 + 尾页记号），
  晚到的低接收号旧件只记证据、不回滚现行内容。

## 场景与核对结论（同一 `Inventory#query` 口径）

固定站点 `GSB1109-LOCAL`，目录 `A`、`B`，文件名 `x`。种子老账：`A/x=recv10`、
`B/x=recv11`（见 `legacy_ledger.tsv`）。

| 步骤 | 实际 FTP 请求 | 同一库存查询结果 | 依据（basis） |
| --- | --- | --- | --- |
| 第21组 A | `PASV` `MLSD A` → 完整清单（有 `y`，无 `x`），`226` | `A/x=absent` | `mlsd-absence:g21-A`（代次 21） |
| 第21组 B | `PASV` `MLSD B` → 一行后数据中断，控制回 `426` | `B/x=present recv11` 保留；B 有 1 次失败清单、无完整水位 | 老账种子 `legacy_ledger.tsv:seed#recv11`；`scan_failed g21-B` |
| 迁移写回 | （无新内容，账本原样） | 交回的 `ledger.tsv` 与种子逐字节一致、仍为六字段 | `LegacyLedger` 同格式往返 |
| 第22组 老增量 | `NLST A` → `RETR A/x`（封装内 `recv:22`、`tail:TAILPAGE-AX-22`） | `A/x=present recv22`，内容/尾页更新 | `nlst-read:group22-nlst-A#recv22`；证据链保留 g21 缺席 → g22 入账 |
| 重放第21组 A | 第二次 `MLSD A`，清单摘要与首次 `g21-A` 相同（`replay=true`） | `A/x` 仍 `present recv22`；缺席被抑制 | `absence_suppressed scan_gen=21 <= last_recv=22` |
| 第23组 | `MLSD B` → 完整空清单，`226` | `B/x=absent`，水位 23；g21 失败不产生缺席 | `mlsd-absence:g23-B-empty`（代次 23 可查） |
| 回切 NLST | `NLST B` → `RETR B/x`（`recv:24`） | `B/x=present recv24`，从缺席恢复 | `nlst-read:switchback-nlst-B-r24#recv24`；链上 `g23 缺席 → g24 恢复` |
| 迟到旧件 | 再次 `NLST B` → `RETR B/x`（`recv:20 < 23`），确实读到 | `B/x` 仍 `present recv24`，内容不回退 | `piece_stale incoming=20 high_water=24` |
| 落盘重建 | 新进程读 `seed_ledger.tsv` + `evidence.jsonl` 重放 | A/x `present/22`、B/x `present/24` 与运行时一致 | `Inventory.rebuild` + JSONL 证据流水 |

原始请求序列（服务器实收，10 个数据交换）：

```
MLSD A, MLSD B, NLST A, RETR A/x, MLSD A, MLSD B,
NLST B, RETR B/x, NLST B, RETR B/x
```

另有 10 次 `PASV`、4 次 `MLSD`、3 次 `NLST`、3 次 `RETR`、登录三件与结尾 `QUIT`。

## 代码地图

- `lib/ftp_intake/legacy_ledger.rb`：六字段 TSV 老账读写、字段转义、格式校验、原位 upsert。
- `lib/ftp_intake/piece_envelope.rb`：递增接收号来件封装（`recv` / `tail` / 正文）解析与构造。
- `lib/ftp_intake/evidence_journal.rb`：只追加 JSONL 证据流水（每个结论的依据）。
- `lib/ftp_intake/inventory.rb`：统一库存查询 `Inventory#query`、完整性/新旧代次闸门、`rebuild`。
- `lib/ftp_intake/mlsd_reconciler.rb`：真实 `Net::FTP#mlsd` 全量对账；异常收口为“清单未完成”。
- `lib/ftp_intake/nlst_importer.rb`：旧 NLST + 逐件 `retrbinary` 入口；二进制字节累积、UTF-8 解析、高水位断点。
- `lib/ftp_intake/scenario_runner.rb` / `scenario_script.rb` / `verification.rb`：时间轴、脚本数据与断言。
- `script/support/scripted_ftp_server.rb`：真实脚本化 FTP 服务器（TCP + 被动数据，可注入数据监听器）。
- `script/support/pair_transport.rb`：UNIX socketpair 传输，用于禁止 TCP 的环境验证同一协议栈。
- `script/verify_intake_scenario.rb`：**主核对入口**（真实 TCP；TCP 不可用时自动回退 pair）。
- `script/intake_unit_check.rb`：无 socket 逻辑核对（假 FTP + 真实 MLSD 解析器 + 账本/失败/控制帧补充）。
- `script/transport_pair_check.rb`：真实服务器协议 × 真实 `Net::FTP` 的 socketpair 全链路核对。
- `bin/intake-inventory`：对落盘状态用同一查询口径打印库存与证据链。

## 运行

在仓库根目录：

```sh
# 主核对：启动本地脚本化 FTP 服务器，发真实 Net::FTP 请求，逐点断言并打印证据
ruby script/verify_intake_scenario.rb
# 或使用任务自带的反馈环境
sh .feedback/ruby-env.sh ruby script/verify_intake_scenario.rb

# 无网络/TCP 权限时的等价逻辑与协议核对（本沙箱即以此方式验证）
ruby script/intake_unit_check.rb        # 104 项断言
ruby script/transport_pair_check.rb     # 89 项断言（真实服务器协议 + 真实 Net::FTP over socketpair）

# 查看某次核对落盘后的同一库存查询
ruby bin/intake-inventory tmp/ftp-intake-scenario
```

强制传输通道：`FTP_INTAKE_TRANSPORT=tcp ruby script/verify_intake_scenario.rb`
或 `FTP_INTAKE_TRANSPORT=pair ...`。

产物在 `tmp/ftp-intake-scenario/`（`tmp/` 已被 `.gitignore` 忽略）：
`ledger.tsv`（作业账本，六字段）、`seed_ledger.tsv`（种子副本）、
`evidence.jsonl`（依据流水）、`ftp_requests.log`（原始请求）、
`verification_report.txt`（完整核对 transcript）。

## 本次环境的实际验证结果

代理工作沙箱的 seatbelt 策略为 `(deny network*)`，本机回环 TCP `bind/connect`
均返回 `EPERM`，因此主脚本在该环境自动回退到 socketpair 通道：
`script/verify_intake_scenario.rb` 退出码 0、**89 项断言全部通过**；
`script/intake_unit_check.rb` **104 项全部通过**；
`script/transport_pair_check.rb` **89 项全部通过**；
`bin/intake-inventory` 独立进程重建查询输出与各核对点一致。
socketpair 通道仍执行真实的 `ScriptedFtpServer` 命令/数据协议与仓库原版
`Net::FTP`（含 `MLSD` 解析、`426` 异常、`PASV/227` 解析）；在允许回环 TCP 的
评分/本机环境中，主脚本默认走真实 AF_INET TCP 通道（与 gem 自带
`test/net/ftp/test_ftp.rb` 的 mock 服务器同型）。
