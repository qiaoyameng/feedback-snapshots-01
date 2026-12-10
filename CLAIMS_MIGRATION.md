# GSB1109-PERSONAL-63014 理赔旧 XLS 迁移与对账台账

本目录在 `xlrd` 2.0.2 基线之上新增了一个自包含的理赔迁移台账包 `claims_ledger/`，
用整数“分”做精确分摊，完整实现题述全部业务规则，并用真实 BIFF `.xls` 夹具与
端到端演示/测试逐条验证。运行时只读依赖 `xlrd`（仓库本身即以可编辑方式安装在
`.venv`）；写出的报表为 CSV（UTF-8 BOM，Excel 可直接打开）与零依赖生成的
合法 `.xlsx`（已用 openpyxl 3.1.5 回读校验）。

## 一键复现

```sh
.venv/bin/python scripts/build_claim_fixtures.py     # （重新）生成旧 XLS 夹具
.venv/bin/python -m claims_ledger demo               # 跑完整时间线并产出全部报表
.venv/bin/python -m pytest -q tests/test_claims_ledger.py
```

核心分摊可单独调用：

```sh
.venv/bin/python -m claims_ledger split 10.00 1 1 1
# {"amounts_yuan": ["3.34", "3.33", "3.33"], "tail_indices": [0], "balanced": true}
```

## 题述规则 → 实现与证据

| 题述要点 | 实现位置 | 关键结果 |
| --- | --- | --- |
| 10.00 元跨三条等权明细，落账合计仍为 10.00 | `claims_ledger/allocate.py`（最大余数法，整数分） | `3.34 / 3.33 / 3.33`，合计 `10.00`（1000 分） |
| 余下一分钱归源表最靠前明细 | 等权时余数平分并列，按源顺序取最前；`Allocation.tail_index=0` | 尾差一分归属行号 `101`（`理赔明细!C2`，原金额格 `理赔明细!E2`） |
| 另一张表同行号、同名项目，一条金额格空着，保留待确认 | `claims_ledger/tables.py` 表头映射；`models.PendingAmount` | 工作表 `同名对照!E9`（行号 401，项目“门诊药品组乙”）为空 → 状态“待确认”，不分摊、不落账 |
| 隔一周重收旧文件，按金额排序导出，尾差归属/来源工作页/原金额格/明细位置对得上 | `scenario.py` 重解析重收件并做坐标级比对；`reports.py` 稳定排序（金额降序、源顺序升序） | 重收件与首批 SHA-256 相同；10 条明细坐标级签名完全一致；排序后尾差行 `101` 仍带“尾差归属=是”及完整定位，排序名次第 2 |
| 核对页同时列已确认小计与待核原金额 | `reports.write_reconciliation_workbook` | `claims_output/核对页.xlsx` 含 `已确认小计`、`待核原金额` 等 8 个页签；同名 CSV |
| 一组已发布后收到权重全零正式签批，最新账该组挂起，其他组仍可发布 | `Ledger.publish` / `apply_zero_weight_approval`（`claims_ledger/ledger.py`） | `G3`（原权重 2:1，原分摊 `4.00/2.00`）→ `suspended`；`G1/G2/G4` 可发布；显式发布 G3 被阻止；v2 合计 `19.00` |
| 跨月更正计入指明的原理赔期间，历史账保持原分摊 | `Ledger.add_correction` + 不可变 `LedgerSnapshot` | `CORR-202612-01`（2026-12 收到，指明 `2026-11`，+1.00）；v1 历史快照仍为 `25.00`（G1 `3.34/3.33/3.33`、G3 `4.00/2.00`）；期间含更正合计 `26.00` |
| 重复来件同一期间只计一次 | `claims_ledger/ingest.py` 按 `(期间, SHA-256)` 去重 | 3 张来件登记（首批 + 隔周重收 + 重复投递），唯一计次 1，两条重复均回填 `duplicate_of` |

## 规范场景数据（夹具）

`claims_ledger/fixtures/`（由 `scripts/build_claim_fixtures.py` 用 xlwt 生成真实 BIFF `.xls`）：

- `claims_202611_first.xls`
  - 工作页 `理赔明细`：表头第 1 行；G1（行号 101–103，等权 1/1/1，原金额格 `E2=10.00`）、
    G2（201–202，1/1，`E5=4.00`）、G3（301–302，权重 2/1，`E7=6.00`）、
    G4（401–403，1/1/1，`E9=5.00`）；组金额锚点放在每组首行原金额格，其余明细金额格留空。
  - 工作页 `同名对照`：与主表相同的行号/项目/物理行；仅 G4 锚点 `E9` 留空，构成唯一待核项。
- `claims_202611_recollect.xls`：与首批字节相同的隔周重收件（文件名不同，溯源保留各自文件名）。
- `correction_202612.xls`：跨月更正单，原理赔期间 `2026-11`。
- `approval_G3_zero_weights.json`：`APPR-202612-007` 正式签批，G3 新权重 `[0, 0]`。

时间线常量集中在 `claims_ledger/scenario.py`（2026-12-04 首批与 v1 发布 →
12-10 全零签批挂起 G3 → 12-11 隔周重收/排序导出/重复投递/跨月更正/v2 发布），
演示确定性、不依赖当前时钟。

## 产物（`claims_output/`）

- `核对页.xlsx`：`已确认小计`、`待核原金额`、`尾差归属`、`按金额排序导出`、
  `最新组状态`、`历史账v1原分摊`、`跨月更正`、`来件登记` 八个页签。
- `按金额排序导出.xlsx` / `按金额排序导出.csv`：财务按金额降序导出，含尾差标记、
  来源文件、来源工作页、原金额格定位、明细单元格/行号。
- 分表 CSV：`核对页_已确认小计.csv`、`核对页_待核原金额.csv`、`尾差归属.csv`、
  `最新账_组状态.csv`、`最新账_有效明细.csv`、`历史账_v1原分摊.csv`、
  `跨月更正.csv`、`来件登记.csv`。
- `summary.json`：全部关键数字与 10 项自检布尔结果（`checks` 全为 `true`）。

## 代码结构

- `claims_ledger/money.py`：元↔分精确转换（Decimal，规避浮点尾差）。
- `claims_ledger/allocate.py`：最大余数加权分摊；全零权重抛 `ZeroWeightGroupError`
  作为挂起信号而非静默除零。
- `claims_ledger/models.py`：`CellRef/DetailSpec/GroupSource/PendingAmount/Posting/
  GroupState/LedgerSnapshot/Correction/Receipt/ZeroWeightApproval`。
- `claims_ledger/xls_reader.py`：xlrd 适配器，给出带坐标的网格；可选 openpyxl 读 xlsx。
- `claims_ledger/tables.py`：中文表头别名映射、分组抽取、空金额待确认、双表同名核对、更正单解析。
- `claims_ledger/ingest.py`：SHA-256 来件去重登记。
- `claims_ledger/ledger.py`：分组入账、版本化不可变快照、发布/阻塞、全零签批挂起、跨月更正。
- `claims_ledger/xlsx_writer.py`、`reports.py`：OOXML 写出与全部报表。
- `claims_ledger/scenario.py`、`cli.py`、`__main__.py`：端到端时间线与命令行。
- `claims_migration.py`：同名门面，re-export 全部公共 API 并提供 `main()`。
- `tests/test_claims_ledger.py`：19 个测试（分摊数学、真实 XLS 解析、待确认、去重、
  重收一致性、排序溯源、发布/挂起、历史不可变、跨月更正、XLSX/CSV 产物）。

## 验证状态

- `.venv/bin/python -m pytest -q tests/`：`103 passed`（含 xlrd 原有全部测试与新增 19 个）。
- `.venv/bin/python -m claims_ledger demo`：10 项场景自检全部 `PASS`，退出码 0。
- `claims_output/核对页.xlsx` 与 `按金额排序导出.xlsx` 经系统 Python 的 openpyxl 3.1.5 回读成功。
