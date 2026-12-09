# GSB1109-PERSONAL-62971 交付说明

本仓库是 XlsxWriter 3.3.4 基线；本次任务以该库为生成器，交付一套可运行、
可复核的“值班维修周报”样件与独立验证，全部为新增文件，未改动
`xlsxwriter/` 库代码。

## 立即验证

```sh
.venv/bin/python build_weekly_report.py
.venv/bin/python -m unittest task_tests.test_weekly_report -v
.venv/bin/python -m weekly_report.verifier output
```

预期：流水线 `总判定：全部通过`；测试 `OK`（10 项）；复核器
`合计 34 项检查，失败 0 项`。

## 需求落点

- 明细/覆盖/中位在日、周两范围可复核：`output/weekly_maintenance_W49_v1_initial.xlsx`
  与 `output/weekly_maintenance_W49_v2_corrected.xlsx` 的
  `维修明细`、`日统计`、`周统计`、`复核公式` 表；口径见
  `weekly_report/model.py`。
- 样件数：同分钟 A=0、B=4、C 计划无读数 → 当天覆盖 2/3、中位 2；
  补签后 B 改到次日（另有实测 10）→ 首日真零（1/2、中位 0），
  次日 2/2、中位 7；全周 5/6、周中位 6 不变。
- 同分钟两单独立不合并、两天原件集合不同：由
  `task_tests/test_weekly_report.py` 与 `weekly_report/verifier.py`
  直接断言工作簿单元格。
- 首次保存与正常打开图点一致：`verifier.py` 解包图表 XML 比对
  `numCache` 与源单元格；`weekly_report/openpyxl_crosscheck.py`
  用 openpyxl 独立读取并另存回环比对（结果在
  `output/verification_report.json` 的 `openpyxl_crosscheck`）。
- 零 vs 未交：图表源列真零写 `0` 点、未交/无排班留空形成 gap；
  关键坑（对图表源列写空单元格/“—”会被 XlsxWriter 缓存兜底成 0）
  已在 `weekly_report/workbook_builder.py` 规避并注释。
- 日报补签只触达受影响日/周：`weekly_report/store.py` 的访问审计与
  `SignoffScopedAccessTest` 断言读取键恰为
  `day:2026-11-30`、`day:2026-12-01`、`week:2026-W49`，无关
  分区文件字节不变；审计结果写入 `output/verification_report.md`。
- 旧文件保持原发布记录、更正重发不多算：`weekly_report/ledger.py`
  只追加、更正幂等、重发仅留痕；v1 文件 SHA-256 流水线前后一致，
  见 `output/release_ledger.json` 与验证报告“发布台账”节。

完整设计与运行说明见 `weekly_report/README.md`；机器可读证据见
`output/verification_report.json`。
