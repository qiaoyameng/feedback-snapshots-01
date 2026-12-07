# nightshift_ftp

混用两家 FTP 供方的夜班取数取证工程。用 Net::FTP 3.13 接本地替身，
对 MLSD/NLST 的 226/502/426 行为做可复核的能力选择与覆盖判定。

## 目录

- `lib/NightShift/FakeFTPServer.pm` — 替身服务端，行为由场景 JSON 驱动。
- `lib/NightShift/FTP/Pair.pm` — Net::FTP 子类，仅覆盖连接建立，
  用 AF_UNIX socketpair 承载控制/数据连接（本机禁止 TCP bind）。
- `lib/NightShift/NightRun.pm` — 取数客户端：FEAT 取证、MLSD/NLST
  分级回退、按终态码判定覆盖、RETR 哈希、结构化回单。
- `bin/setup_fixtures.pl` — 生成夹具目录树与六份场景配置。
- `bin/night_driver.pl` — 单场驱动（支持 `--probe-order` 强制复核）。
- `bin/run_all.sh` — 顺序跑首轮、重连、两类变异及强制复核共八场。
- `bin/verify_receipts.pl` — 汇总每场命令—回复码链与覆盖结论。
- `scenarios/` — 替身行为配置（两站 banner/FEAT 相同，目录行为独立）。
- `fixtures/` — 替身背后的本地文件树。
- `receipts/` — 结构化回单与历史能力库 `history_store.json`。
- `transcripts/` — 客户端原始对话 `*.ftp.log` 与服务端日志 `*.server.log`。
- `downloads/` — RETR 落地文件，可与回单 SHA-256 对照。
- `doc/夜班能力选择方案.md` — 方案正文与逐场诊断、重试、覆盖判定。

## 运行

```
bin/run_all.sh
perl bin/verify_receipts.pl receipts   # 汇总命令—回复码链
perl bin/assert_evidence.pl receipts   # 硬性断言，不符即非零退出
```

## 关键判定（只认当次会话终态）

- `226`：覆盖成立；0 行 + 226 才是空目录。
- `502`（无 150）：命令被拒，不即时重试，换方法并登记能力差异。
- `150` 后 `426`：传输中止，0 行不可信，换新数据连接有限重试。
- 历史成功只决定下次先试哪个命令，不代替当次证据。
