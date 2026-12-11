# 质检日报场景交付说明（GSB1109-PERSONAL-63124）

本目录在 Huey 3.5.4 仓库内新增自包含包 `qc_daily/` 与入口脚本 `qc_daily_demo.py`，
用**真实 Huey Sqlite 任务执行与结果库**复现题目场景，并生成可独立读回的试算/正式出口。
详细说明见 `qc_daily/README.md`，验收逻辑见 `qc_daily/verify.py`（25 项检查），
测试见 `qc_daily/tests/test_qc_daily.py`（11 项，含跨进程回执读回与真实 Worker 线程）。

## 一键验收

```sh
.venv/bin/python -m qc_daily.cli run      # 重建 qc_daily/runtime 与 qc_daily/exports，末尾自检
.venv/bin/python -m qc_daily.cli verify   # 25/25 通过，退出码 0
.venv/bin/python -m qc_daily.cli verify --json
.venv/bin/python -m pytest -q -o addopts= qc_daily/tests
```

本次交付已在当前工作区执行过上述命令：`run` 自检 25/25、pytest 11/11、
Huey 基线 `huey/tests/test_serializer.py huey/tests/test_signals.py` 17/17；
另用真实 `huey_consumer qc_daily.huey_app.huey` 子进程冒烟执行任务并按回执读回成功。

## 题目要求 → 证据

| 题目要求 | 实现与证据 |
| --- | --- |
| 实际 Huey 结果，两个可独立读回的试算/正式出口 | 14 张 `QC-*` 回执均为 Huey 任务 id，结果在 `qc_daily/runtime/quality_huey.db`（peek 非破坏读回）；出口 JSON 就是 Huey 任务返回值，另有独立 Markdown；索引 `qc_daily/exports/receipt_index.json`（含跨实例读回哈希） |
| 按回执查试算和正式 | `.venv/bin/python -m qc_daily.cli receipt <回执号>`；如 `QC-TRIAL-K-OLD-20261212-02`、`QC-OFFICIAL-DAILY-20261212-V2` |
| K 旧组正式 R1=2、R2=5；同覆盖试算 8 | 事实回执 `QC-FACT-K-OLD-R1/R2-20261212`；试算回执 `QC-TRIAL-K-OLD-20261212-01/02` 均为 8，范围 `K\|OLD\|R1,R2`；v1 正式回执 `QC-OFFICIAL-DAILY-20261212-V1` 合计 7 |
| 新组 5 的试算来自批号 H | 回执 `QC-TRIAL-H-NEW-20261212-01` 结果 5、范围 `H\|NEW\|H-ITEM-1`；在试算出口 `out_of_scope_trials` 中标记排除 |
| 转移票确指 K 的 R1，不涉及 R2 | `qc_daily/runtime/inputs/transfer_ticket_K_R1.json`（`line=R1, quantity=2, excluded_lines=[R2]`），凭据回执 `QC-CRED-XFER-K-R1-20261212-01`；正式出口任务内置约束校验 |
| 交班单移动已确认 2 件；试算仍给旧组返回此前版次 | 交班单 `handover_SHIFT_20261212_01.json` + 回执 `QC-CRED-SHIFT-20261212-01`；留痕 `qc_daily/runtime/reads/old_group_trial_after_withdrawal.json`（仍读回采用版 `...-02`=8） |
| 新正式合计 7：旧组 5、新组 2 | `qc_daily/exports/official/official_daily_20261212_v2.json`（Huey 回执 `QC-OFFICIAL-DAILY-20261212-V2`，`group_totals={OLD:5,NEW:2}`） |
| 旧组原同范围差额与两份历史试算可重读 | 试算出口 `historical_same_scope[0]`：差额 +1（R1 +1、R2 0），两份回执 `...-01/...-02` 均可按 receipt 重读；检查 `two_historical_k_old_trials_reread`、`historical_same_scope_difference_locked` |
| 转移后两组缺同范围可比试算，显示差额待核格 | 试算出口 `current_cells` 两格 `cell_status=difference_pending_verification`、差额/试算值为 null；检查 `post_transfer_cells_show_difference_pending` |
| H 的 5 不得变成当前差额或正式计数 | 检查 `batch_h_5_never_becomes_current_difference_or_count`；v2 新组仅 K/R1=2 |
| 已发旧日结保留旧归属；晚到重投只算同一次来件 | v1 文件 sha256 前后一致（检查 `v1_issued_old_settlement_keeps_old_attribution`）；首次回执 `QC-INTAKE-SHIFT-...-01`=applied，重投 `...-REDUP`=duplicate（Huey KV 去重），state 中应用转移恰好 1 条 |
| 撤出后、正式切换前读现版仍见完整原日报 | 留痕 `qc_daily/runtime/reads/current_before_switch.json`：指针仍为 v1、文档含 OLD R1=2/R2=5 合计 7；切换回执 `QC-SWITCH-NEW-20261212-01` 后才发布 v2 |
| 下一版两个归属同时有效 | v2 单文档同时含 OLD=5 与 NEW=2；检查 `next_version_both_attributions_simultaneously_valid` |
| 报告追到采用试算、输入和交班凭据 | `qc_daily/exports/daily_report_20261212.md`（JSON 为 Huey 回执 `QC-REPORT-DAILY-20261212-V2` 的结果）第四章追溯链：采用试算回执+输入 sha256、全部输入哈希、转移票/交班单/切换回执与文档哈希、来件投递记录 |

机器可读验收结果：`qc_daily/exports/verification_report.json`（`run` 生成）。
运行流水：`qc_daily/runtime/events.jsonl`；版本指针与幂等状态：`qc_daily/runtime/state.json`。
