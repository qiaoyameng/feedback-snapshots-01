# 值班维修周报样件（GSB1109-PERSONAL-62971）

用 XlsxWriter 实现的“值班维修周报”端到端样件：同分钟维修单不合并、
显式零与未交/无读数严格区分、日/周双口径可复核、补签只触碰受影响
日与周、发布台账只追加且更正重发不多算。

## 一键运行

仓库根目录（`.venv` 已按 `.feedback/README.md` 以可编辑方式安装本仓库
XlsxWriter 3.3.4）：

```sh
.venv/bin/python build_weekly_report.py
```

也可用系统 Python（已安装 xlsxwriter；openpyxl 仅用于交叉检查，缺失时
自动跳过该附加检查）：

```sh
python3 build_weekly_report.py
```

测试：

```sh
.venv/bin/python -m unittest task_tests.test_weekly_report -v
python3 -m pytest task_tests/test_weekly_report.py -q -p no:rerunfailures
```

只复核已生成的工作簿（纯标准库解包 XML）：

```sh
.venv/bin/python -m weekly_report.verifier output
```

## 产物（`output/`）

- `weekly_maintenance_W49_v1_initial.xlsx`：首次发布 v1（题面样件口径）。
- `weekly_maintenance_W49_v2_corrected.xlsx`：补签 `SIGN-20261210-01`
  把 B 改到次日 2026-12-01 后的更正版。
- `store/partitions/YYYY-MM-DD.json`、`store/weeks/YYYY-Www.json`：
  日期分区与周滚动表；补签后只有 `2026-11-30`、`2026-12-01`、
  `2026-W49` 三个文件被改写。
- `release_ledger.json`：只追加发布/更正/重发台账。
- `verification_report.json`、`verification_report.md`：34 项独立检查
  与 openpyxl 交叉打开/另存回环结果。
- `openpyxl_reopen/`：openpyxl 正常打开并另存的回环副本。

## 样件数据与预期数

锚定 2026-W49（2026-11-30 周一至 12-06 周日）。

| 时点 | 日期 | 工单 | 结果 |
| --- | --- | --- | --- |
| v1 样件日 | 2026-11-30 | A `YJ-20261130-A` 09:00 耗时 **0**；B `YJ-20261130-B` 同分钟耗时 **4**；C `YJ-PLAN-20261130-C` 计划无读数 | 覆盖 **2/3**，中位 **2** |
| v1 次日 | 2026-12-01 | E `YJ-20261201-E` 实测 **10** | 覆盖 1/1，中位 10 |
| 空缺日 | 2026-12-02 | 全天未交日报 | 无中位、图表缺口 |
| 其他日 | 12-03 F=6、12-04 H=12；12-05/06 无排班 | — | — |
| v2 首日 | 2026-11-30 | 只剩 A=0 与 C 无读数（B 移出） | 覆盖 **1/2**，中位 **0**（真零图点） |
| v2 次日 | 2026-12-01 | E=10 + 改入 B=4 | 覆盖 **2/2**，中位 **7** |
| 全周 W49 | v1/v2 | 6 张计划单、5 个读数；耗时池 `[0,4,6,10,12]` | 覆盖 **5/6**，周中位 **6**（改期不变） |

v2 两天的原件集合互不相交：11-30 为
`YJ-20261130-A`、`YJ-PLAN-20261130-C`；12-01 为
`YJ-20261201-E`、`YJ-20261130-B`（B 的原原件号保留并带补签轨迹）。

## 工作簿工作表

- `封面复核`：版本、口径约定、本版验收指标实际值与出处。
- `维修明细`：一单一一行；A/B 同分钟但两行、两个原件号；耗时列显式
  写数值 `0`（红色加粗）或完全不写单元格（无读数）；B 在 v2 中带
  补签单号、批准时间与改期轨迹。
- `日统计`：7 天日历轴的提交状态、计划/读数、覆盖分数与百分比、
  实测耗时列表、中位、零值/无读数计数，以及图表专用源列
  `图表标签`（L）与 `图表用中位值`（M）。
- `周统计`：W48 上下文周与 W49 的周口径汇总（池化中位）。
- `趋势图`：每日中位耗时折线（圆点标记+数据标签，`dispBlanksAs=gap`）
  与每日覆盖率柱图。
- `发布记录`：本版可见的台账行；v1 只有 `REL-2026-W49-V1`，
  v2 含 `REL-...` 与 `COR-...`。
- `复核公式`：`COUNTIF/COUNTIFS/MEDIAN(IF(...))` 活公式（含数组
  公式），并写入 Python 口径缓存值，Excel 打开可重算比对。

## 关键实现约束（对应题面故障点）

- **缓存指向最终日期列**：所有明细与统计先按最终版本写盘，图表最后
  引用 `日统计!$L$4:$L$10` / `$M$4:$M$10`；XlsxWriter 在
  `close()` 时从已写入的单元格表回填 `numCache`，缓存与源同源。
  `verifier` 再解包 `xl/charts/chart*.xml` 逐点比对。
- **零与空缺不能混**：图表源列中，真零写数字 `0`（缓存生成
  `<c:pt idx="i"><c:v>0</c:v></c:pt>`）；未交/无排班的日期
  **完全不写该单元格**。注意不能对图表源列写 `"—"` 文本或
  `write_blank` 带格式空单元格——XlsxWriter 的缓存回填会把空串/
  非数值兜底成 `0`，反而制造“空位变零”。
- **同分钟不合并**：数据模型以 `ticket_id` 为唯一键，`minute_key`
  只用于显式标注同分钟；汇总全部基于明细行。
- **补签增量读取**：`PartitionStore.load_day/load_week_rollup`
  是唯一读取入口并记 `access_log`；`DateCorrectionSignoff.move_ticket`
  固定读取原日、新日两个分区与共同 ISO 周的滚动表，更新两个日行后
  重建周汇总。测试用真实 JSON 分区目录断言访问键精确为
  `day:2026-11-30`、`day:2026-12-01`、`week:2026-W49`，且无关
  分区/周文件字节不变。
- **发布台账幂等**：`ReleaseLedger` 只追加；同一 `correction_id`
  重复登记返回原记录；`record_resend` 只追加重发留痕，不增加
  发布数/更正数。v1 文件写出后流水线不再触碰，结束时 SHA-256
  与台账记录一致。

## 代码结构

| 文件 | 职责 |
| --- | --- |
| `model.py` | 工单/分区/统计数据类、覆盖与中位口径、周滚动表 |
| `seed.py` | 题面样件与无关日期/周的确定性数据 |
| `store.py` | 分区存储、访问审计、补签改期服务 |
| `ledger.py` | 只追加发布台账与计数摘要 |
| `workbook_builder.py` | XlsxWriter 工作簿/图表/公式生成 |
| `verifier.py` | 纯标准库 xlsx/图表缓存解析与 34 项规格检查 |
| `openpyxl_crosscheck.py` | openpyxl 独立打开、缓存比对与另存回环 |
| `../build_weekly_report.py` | 端到端流水线与报告生成入口 |
| `../task_tests/test_weekly_report.py` | 10 个 unittest/pytest 兼容验收测试 |
