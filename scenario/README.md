# GSB1109-PERSONAL-62848：FTP 日报 / 周封清单替代核对

本题在仓库自带的 `Net::FTP`（`lib/net/ftp.rb` 0.3.9）之上，构建一个可运行的
FTP 日报-周件 reconciliation 场景，并真实执行“发现成员 → 定版次 → 校验分区 →
定替代范围 → 撤回回退 → 出统计”的全过程。

## 场景安排（与题目三要素一一对应）

- 两个完整日报：`ftp_root/daily/2026-11-30/`（D1）与 `ftp_root/daily/2026-12-03/`（D4），
  每个日期目录含 `daily_report_<date>.csv`（3 站 × 24 小时 = 72 行）与 `collection.json`
  （采集时间、行数、SHA-256）。
- 一个跨文件分日条目：`2026-12-01`（D2）站点 `S02`（二号站）当日 24 小时拆在
  `weekly/2026-W49/v{1,2}/w49_v*_2026-12-01_S02_shard1.csv`（00–11 时，12 行）与
  `..._shard2.csv`（12–23 时，12 行）两个成员里；另有 `..._main.csv` 承载 S01+S03。
- 一次周件撤回：`weekly/2026-W49/v1/`（2026-12-06 封存）覆盖 D2、D3
  （含 `w49_v1_2026-12-02_all.csv`）；`v2/`（2026-12-07 封存）只保留 D2 三个成员，
  清单声明 `withdrawn_dates=["2026-12-02"]`；`weekly/CURRENT` 从 `2026-W49/v1`
  改指 `2026-W49/v2`。D3 报表回退到 `daily/2026-12-02/` 原始日报，归属与数值不变。

## 目录

- `ftp_root/`：模拟 FTP 服务器根目录（由 `dataset.rb` 确定性生成，可随时重建）。
- `lib/gsb_recon/dataset.rb`：数据模型、确定性读数、固件/清单生成。
- `lib/gsb_recon/ftp_server.rb`：FTP 服务端会话（USER/PASS/PWD/CWD/TYPE/PASV/LIST/
  NLST/RETR/SIZE/MDTM/QUIT），TCP 与进程内回环共用同一协议处理。
- `lib/gsb_recon/loopback.rb`：沙箱禁止 TCP 绑定/连接时，用 `Socket.pair(:UNIX)`
  承载真实 `Net::FTP` 协议栈的传输垫片。
- `lib/gsb_recon/reconciler.rb`：核对引擎（读取计划、版次选择、分区完整性、
  替代范围、撤回检测与回退、统计、保留台账、状态落盘）。
- `lib/gsb_recon/report.rb`：生成 `REPORT.md`。
- `bin/build_fixture.rb`：`v1` / `v2` 阶段重建固件。
- `bin/ftp_fixture_server.rb`：真实 TCP FTP 服务（普通环境使用）。
- `bin/run_demo.rb`：两阶段编排（v1 首跑 → 发布 v2 撤回 → 当前 v2 跑），产出报告。
- `bin/self_check.rb`：对产物断言题目规则（范围、分片合并、撤回连续性、保留、最小读取）。
- `work/`：运行产物（计划 JSON、结果 JSON、状态、CSV、FTP 协议记录、`phase1/`）。
- `REPORT.md`：本次实际运行的完整读取计划、每日统计、目录与文件清单。

## 运行

受限沙箱（本机当前环境禁止 `bind/connect` 非放行端口）下，用回环传输即可，
客户端仍是仓库真实 `Net::FTP`，命令/应答/数据通道全部真实发生：

```sh
cd <workspace-root>
ruby -Ilib scenario/bin/run_demo.rb --transport loopback
ruby scenario/bin/self_check.rb
```

在允许本地 TCP 的环境中，可跑真实网络 FTP：

```sh
ruby scenario/bin/build_fixture.rb v2
ruby scenario/bin/ftp_fixture_server.rb --root scenario/ftp_root --port 2121 &
ruby -Ilib scenario/bin/run_demo.rb --transport tcp --port 2121
ruby scenario/bin/self_check.rb
```

## 关键判定

- 替代范围 = 生效完成版次（`CURRENT` 指针或最高 sealed 版本）中，经实际 LIST 成员、
  清单字节/哈希、CSV 行数与每站 24 小时覆盖全部证实完整的日期。
- 分日分片必须序号齐备、合并后小时连续才可替代；否则该日保持日报来源。
- 补取只针对范围外日期与缺失成员（计划中不读取 v1 的 D3 数据文件，只读 v1 清单做版次 diff）。
- 日报只读不删；撤回时复用原日报并保留 `collected_at/report_id/sha256` 归属，
  且与上一轮周件落账统计逐站核对一致。
