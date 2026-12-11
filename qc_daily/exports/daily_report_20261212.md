# 质检日报（可追溯版） · 2026-12-12

- 日报装配回执：`QC-REPORT-DAILY-20261212-V2`
- 当前正式版：**v2**（回执 `QC-OFFICIAL-DAILY-20261212-V2`）
- 试算出口回执：`QC-TRIAL-EXPORT-20261212`；真正采用的试算：`QC-TRIAL-K-OLD-20261212-02`（结果 8）

## 一、正式合计（转移后下一版，两个归属同时有效）

| 归属 | 范围 | 正式计数 |
| --- | --- | --- |
| 旧组 OLD | K/R2 | 5 |
| 新组 NEW | K/R1（由旧组移入） | 2 |
| **合计** | K 日结 | **7** |

## 二、版本可见性（切换窗口读到完整原日报）

- 旧组撤出 2 件后、新组正式切换前，`现版` 指针仍指向已发旧日结 `QC-OFFICIAL-DAILY-20261212-V1`：旧组完整为 R1=2、R2=5，合计 7。
- 窗口读取留痕：`reads/current_before_switch.json`；切换确认 `QC-SWITCH-NEW-20261212-01` 后才发布 v2。
- 已发旧日结文件哈希在发布后保持不变，旧归属永久保留。

## 三、试算与差额

- 旧组 K 转移前同覆盖试算 8（两份历史回执 `QC-TRIAL-K-OLD-20261212-01`、`QC-TRIAL-K-OLD-20261212-02` 均可重读），对 v1 同范围正式 7 的差额为 **+1**，已锁定可重读。
- 转移后旧组（K/R2）与新组（K/R1）均无同范围可比试算，两个差额格均为 **差额待核**。
- 批号 H 给新组的试算 5 属不同范围，仅作历史试算按回执保留，**不计入**当前差额或正式数。
- 转移后按旧组查询试算，Huey 仍返回此前版次 `QC-TRIAL-K-OLD-20261212-02`（8）。

## 四、追溯链：采用的试算 / 输入 / 交班凭据

### 真正采用的试算

| 项 | 值 |
| --- | --- |
| Huey 回执 | `QC-TRIAL-K-OLD-20261212-02` |
| 任务 | qc_daily.compute_trial |
| 试算结果 | 合计 8（分行 R1=3, R2=5） |
| 输入试算单 | `inputs/trial_K_OLD_full_sheet_02.json` |
| 输入哈希 | `8901489d6897cdd8f41e7f167b67c8dd5aa7addbe90e497e5cb052dd8c91fb6e` |

### 输入台账

| 输入文档 | 类型 | sha256 |
| --- | --- | --- |
| inputs/fact_K_OLD_R1.json | confirmed_fact_input | `83a183f9d4a417375726074ae634ffc653b27d9949e104bd8eb56281549b54f8` |
| inputs/fact_K_OLD_R2.json | confirmed_fact_input | `778138aefa20176287b33f836eb462347eb30f991e12dc0e61a217556b3d667e` |
| inputs/trial_K_OLD_full_sheet_01.json | trial_sheet_input | `f7191cf29e2131a9d5510e41f2ee61059737cb22b16acb70f866b9c5067ce2c4` |
| inputs/trial_K_OLD_full_sheet_02.json | trial_sheet_input_adopted | `8901489d6897cdd8f41e7f167b67c8dd5aa7addbe90e497e5cb052dd8c91fb6e` |
| inputs/trial_H_NEW_sheet.json | trial_sheet_input_out_of_scope | `22dbfd87050f307e957fe39a3ec3ac2087168bfe792a96769299b22e47008abe` |

### 交班与切换凭据

| 凭据 | 编号 | Huey 回执 | 文件哈希 |
| --- | --- | --- | --- |
| 转移票（仅 K/R1=2，排除 R2） | XFER-K-R1-20261212-01 | `QC-CRED-XFER-K-R1-20261212-01` | `23e9947c60bc42dcfb8daf14`… |
| 交班单 | SHIFT-20261212-01 | `QC-CRED-SHIFT-20261212-01` | `39827a78bb452a37d503d729`… |
| 接收组正式切换 | SWITCH-NEW-20261212-01 | `QC-SWITCH-NEW-20261212-01` | `45d3b83f4c0950dffe0deb18`… |

### 来件投递与幂等

| 来件 | 投递回执 | Huey 处理结果 |
| --- | --- | --- |
| IN-20261212-SHIFT-001 | `QC-INTAKE-SHIFT-20261212-01` | applied（首次） |
| IN-20261212-SHIFT-001 | `QC-INTAKE-SHIFT-20261212-01-REDUP` | duplicate（同一次来件重投，未重复计数） |

### 正式出口版本

| 版本 | Huey 回执 | 出口文件 | 文件 sha256 |
| --- | --- | --- | --- |
| v1 | `QC-OFFICIAL-DAILY-20261212-V1` | official/official_daily_20261212_v1.json | `6dbe7e4fc98f7ab5c50a9938`… |
| v2 | `QC-OFFICIAL-DAILY-20261212-V2` | official/official_daily_20261212_v2.json | `f6c3f200b8249eb8880f085d`… |

## 五、回执读回清单

全部 `QC-*` 回执均写入持久化 Huey SQLite 结果库，可用以下命令独立读回：

```sh
.venv/bin/python -m qc_daily.cli receipt QC-TRIAL-K-OLD-20261212-02
.venv/bin/python -m qc_daily.cli receipt QC-OFFICIAL-DAILY-20261212-V2
.venv/bin/python -m qc_daily.cli verify
```

