# 计量产量重核对账报告

生成时间：2026-12-11T01:20:44+08:00

## 批次版本 B0001（daily_report）

- 触发：终端事件清单、交班补票与两份重开结果导入后的首期日报
- 父版本：无（首期）
- 已确认新增合计：220
- 已确认组：D01|CYC-D01-20261210、D02|CYC-D02-20261211、D04|CYC-D04-20261211
- 待确认组：D03|CYC-D03-20261211
- 替换记录：0 条
- 正文重读行数：22

### 组 D01|CYC-D01-20261210 — confirmed

| 事件号 | 班次 | 原读数 | 生效读数 | 增量 | 状态 | 基线来源 | 原件 | 原因 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| E01 | 2026-12-10/A | 1010 | 1010 | 10 | confirmed | work_order_opening | terminal_events.csv:2 |  |
| E02 | 2026-12-10/A | 1025 | 1025 | 15 | confirmed | previous_reading | terminal_events.csv:3 |  |
| E03 | 2026-12-10/A | 1025 | 1025 | 0 | zero | previous_reading | terminal_events.csv:4 |  |
| E04 | 2026-12-10/B | 1040 | 1040 | 15 | confirmed | previous_reading | terminal_events.csv:5 |  |
| E05 | 2026-12-10/B | 12 | 12 | 12 | confirmed | restart_reset:RR-D01-01 | terminal_events.csv:6 |  |
| E06 | 2026-12-10/B | 30 | 30 | 18 | confirmed | previous_reading | terminal_events.csv:7 |  |
| E07 | 2026-12-11/C | 45 | 45 | 15 | confirmed | previous_reading | terminal_events.csv:8 |  |
| E08 | 2026-12-11/C | 8 | 8 | 8 | confirmed | restart_reset:RR-D01-02 | terminal_events.csv:9 |  |
| E09 | 2026-12-11/A | 20 | 20 | 12 | confirmed | previous_reading | terminal_events.csv:10 |  |

### 组 D02|CYC-D02-20261211 — confirmed

| 事件号 | 班次 | 原读数 | 生效读数 | 增量 | 状态 | 基线来源 | 原件 | 原因 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| F01 | 2026-12-11/A | 506 | 506 | 6 | confirmed | work_order_opening | terminal_events.csv:11 |  |
| F02 | 2026-12-11/A | 520 | 520 | 14 | confirmed | previous_reading | terminal_events.csv:12 |  |
| F03 | 2026-12-11/B | 535 | 535 | 15 | confirmed | previous_reading | terminal_events.csv:13 |  |

### 组 D03|CYC-D03-20261211 — pending

| 事件号 | 班次 | 原读数 | 生效读数 | 增量 | 状态 | 基线来源 | 原件 | 原因 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| G01 | 2026-12-11/A | 300 | 300 | 20 | confirmed | work_order_opening | terminal_events.csv:14 |  |
| G02 | 2026-12-11/B | 150 | 150 | -150 | pending | previous_reading | terminal_events.csv:15 | unexplained_reading_drop;unconfirmed_restart |
- 待确认：[unconfirmed_restart] 重启记录 RR-D03-01 尚未单独确认
- 待确认：[unexplained_reading_drop] 事件 G02 读数由 300 降至 150，无已确认重启或获准勘误解释
- 待确认：[unconfirmed_restart] 读数下降附近存在未确认重启记录 RR-D03-01

### 组 D04|CYC-D04-20261211 — confirmed

| 事件号 | 班次 | 原读数 | 生效读数 | 增量 | 状态 | 基线来源 | 原件 | 原因 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| H01 | 2026-12-11/A | 1010 | 1010 | 10 | confirmed | work_order_opening | terminal_events.csv:16 |  |
| H02 | 2026-12-11/A | 1020 | 1020 | 10 | confirmed | previous_reading | terminal_events.csv:17 |  |
| H03 | 2026-12-11/B | 1030 | 1030 | 10 | confirmed | previous_reading | terminal_events.csv:18 |  |
| H04 | 2026-12-11/B | 1040 | 1040 | 10 | confirmed | previous_reading | terminal_events.csv:19 |  |
| H05 | 2026-12-12/C | 1050 | 1050 | 10 | confirmed | previous_reading | terminal_events.csv:20 |  |
| H06 | 2026-12-12/C | 1060 | 1060 | 10 | confirmed | previous_reading | terminal_events.csv:21 |  |
| H07 | 2026-12-12/C | 1070 | 1070 | 10 | confirmed | previous_reading | terminal_events.csv:22 |  |
| H08 | 2026-12-12/C | 1080 | 1080 | 10 | confirmed | previous_reading | terminal_events.csv:23 |  |

## 批次版本 B0002（correction）

- 触发：迟到获准勘误 CR-D04-01，仅重算受影响周期 D04|CYC-D04-20261211
- 父版本：B0001
- 已确认新增合计：220
- 已确认组：D01|CYC-D01-20261210、D02|CYC-D02-20261211、D04|CYC-D04-20261211
- 待确认组：D03|CYC-D03-20261211
- 替换记录：1 条
- 正文重读行数：8

### 组 D01|CYC-D01-20261210 — confirmed

| 事件号 | 班次 | 原读数 | 生效读数 | 增量 | 状态 | 基线来源 | 原件 | 原因 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| E01 | 2026-12-10/A | 1010 | 1010 | 10 | confirmed | work_order_opening | terminal_events.csv:2 |  |
| E02 | 2026-12-10/A | 1025 | 1025 | 15 | confirmed | previous_reading | terminal_events.csv:3 |  |
| E03 | 2026-12-10/A | 1025 | 1025 | 0 | zero | previous_reading | terminal_events.csv:4 |  |
| E04 | 2026-12-10/B | 1040 | 1040 | 15 | confirmed | previous_reading | terminal_events.csv:5 |  |
| E05 | 2026-12-10/B | 12 | 12 | 12 | confirmed | restart_reset:RR-D01-01 | terminal_events.csv:6 |  |
| E06 | 2026-12-10/B | 30 | 30 | 18 | confirmed | previous_reading | terminal_events.csv:7 |  |
| E07 | 2026-12-11/C | 45 | 45 | 15 | confirmed | previous_reading | terminal_events.csv:8 |  |
| E08 | 2026-12-11/C | 8 | 8 | 8 | confirmed | restart_reset:RR-D01-02 | terminal_events.csv:9 |  |
| E09 | 2026-12-11/A | 20 | 20 | 12 | confirmed | previous_reading | terminal_events.csv:10 |  |

### 组 D02|CYC-D02-20261211 — confirmed

| 事件号 | 班次 | 原读数 | 生效读数 | 增量 | 状态 | 基线来源 | 原件 | 原因 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| F01 | 2026-12-11/A | 506 | 506 | 6 | confirmed | work_order_opening | terminal_events.csv:11 |  |
| F02 | 2026-12-11/A | 520 | 520 | 14 | confirmed | previous_reading | terminal_events.csv:12 |  |
| F03 | 2026-12-11/B | 535 | 535 | 15 | confirmed | previous_reading | terminal_events.csv:13 |  |

### 组 D03|CYC-D03-20261211 — pending

| 事件号 | 班次 | 原读数 | 生效读数 | 增量 | 状态 | 基线来源 | 原件 | 原因 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| G01 | 2026-12-11/A | 300 | 300 | 20 | confirmed | work_order_opening | terminal_events.csv:14 |  |
| G02 | 2026-12-11/B | 150 | 150 | -150 | pending | previous_reading | terminal_events.csv:15 | unexplained_reading_drop;unconfirmed_restart |
- 待确认：[unconfirmed_restart] 重启记录 RR-D03-01 尚未单独确认
- 待确认：[unexplained_reading_drop] 事件 G02 读数由 300 降至 150，无已确认重启或获准勘误解释
- 待确认：[unconfirmed_restart] 读数下降附近存在未确认重启记录 RR-D03-01

### 组 D04|CYC-D04-20261211 — confirmed

| 事件号 | 班次 | 原读数 | 生效读数 | 增量 | 状态 | 基线来源 | 原件 | 原因 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| H01 | 2026-12-11/A | 1010 | 1010 | 10 | confirmed | work_order_opening | terminal_events.csv:16 |  |
| H02 | 2026-12-11/A | 1020 | 1020 | 10 | confirmed | previous_reading | terminal_events.csv:17 |  |
| H03 | 2026-12-11/B | 1030 | 1030 | 10 | confirmed | previous_reading | terminal_events.csv:18 |  |
| H04 | 2026-12-11/B | 1040 | 1046 | 16 | confirmed | previous_reading | terminal_events.csv:19 |  |
| H05 | 2026-12-12/C | 1050 | 1050 | 4 | confirmed | previous_reading | terminal_events.csv:20 |  |
| H06 | 2026-12-12/C | 1060 | 1060 | 10 | confirmed | previous_reading | terminal_events.csv:21 |  |
| H07 | 2026-12-12/C | 1070 | 1070 | 10 | confirmed | previous_reading | terminal_events.csv:22 |  |
| H08 | 2026-12-12/C | 1080 | 1080 | 10 | confirmed | previous_reading | terminal_events.csv:23 |  |
