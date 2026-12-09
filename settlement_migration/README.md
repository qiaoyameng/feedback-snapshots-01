# 结算班组布局迁移

把三种实际布局的结算来件迁移成可审计的事实表，并保留“按实际布局版本重开”所需的
全部溯源信息。

## 布局版本

| 版本 | 识别方式 | 班组归属规则 |
| --- | --- | --- |
| `v1-legacy-merged-title` | 合并单元格标题（如 `综合班(G-CREW-01)`） | 标题下的数据行继承该班组，直到下一个标题或小计 |
| `v2-two-column` | `班组编号/班组名称` 两列 | 每行自带班组编号与名称 |
| `v1v2-mixed-transition` | 同一页同时出现以上两种结构 | 各段按其实际布局分别确认 |

解析约定：

- 合并标题若延到下一物理行，被覆盖行只算标题区，不会产生交易，也不会断开组。
- 纯排版空行不结束班组。
- 两个班组显示名可以相同（综合班），实际以班组编号区分，互不影响。
- 归属无法确定的交易进入隔离表，不进入事实表。

## 单位解析优先级

1. 该笔交易的有效改签 / 明确改签（`resign_unit` / `sign_unit`，按交易定位）。
2. 交易行自带单位（`row_unit`）。
3. 班组已签默认单位，且未被撤销（`signed_default`）。
4. 否则单位缺失（`missing`）。

签署按 **班组编号 + 文档 + 页 + 覆盖行范围** 生效；撤销默认后，没有有效改签的真实
交易保持单位缺失。签署事件以 `event_id` 为自然键，重复发送（含更正重发）只应用一次。

## 运行

```sh
# 1. 重新生成来件（旧 XLS / 过渡页 / 新表 + 签署账本）
.venv/bin/python -m settlement_migration.build_fixtures

# 2. 按实际布局重开并迁移
.venv/bin/python -m settlement_migration.run_migration

# 3. 测试
.venv/bin/python -m pytest -q -o addopts= tests/test_settlement_migration.py
```

环境无网络且没有 xlwt/openpyxl，旧 XLS 由 `mini_xls.py` 用标准库生成最小 BIFF8
（OLE2 复合文档 + SST + MERGEDCELLS），可被 xlrd 以 `formatting_info=True` 完整解析。

## 产物（`settlement_migration/output/`）

- `fact_transactions.csv`：事实交易。含真实班组编号/名称、有效单位及解析依据
  （`resolution_basis`）、覆盖的原行范围 `covered_original_range`、确认版本
  `confirmation_version`、来源文档/页/行。
- `section_boundaries.csv`：每个受影响页的班组段、小计行号、段起止行与相邻已签组边界。
- `quarantine.csv`：归属不能确定的行及原始内容。
- `duplicate_sends.csv`：重复发送/更正记录，标注保留行与被替换行，不新增事实行。
- `reopen_manifest.csv`：每页按哪个实际布局版本重开、段数、事实数与隔离数。

旧档始终由其自身实际规则重开：确认版本逐段记录在 `section_boundaries.csv`，逐笔记录
在 `fact_transactions.csv` 的 `confirmation_version` 列。
