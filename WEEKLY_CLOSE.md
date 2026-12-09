# 供应商旧 XLS 周报对账与版次切换（`weekly_close`）

本题在 `xlrd 2.0.2` 仓库内新增一个纯标准库 + `xlrd` 的对账子系统 `weekly_close/`，
把题面的业务规则实现为可运行、可测试、可逐条对账的管线，并附带一套**真实旧版 `.xls`**
 canonical 夹具（由包内最小 BIFF8/CFB 写入器生成，可被本仓库 `xlrd` 直接读取）。

## 一句话结论

题面场景已端到端跑通：签明完整的周一新版 `v2` 中 **A 撤销、B 更正（10→12、1000→1200）、
N 新增**；同周周二原件的 **C 仍在原 `v1` 版次可查**；只有空白第一页、缺完整覆盖证明的
区域补送被**整批拒绝且不撤账**；4 个尾部总计里形似交易号的字符串全部定位并排除；
中断在提交前回滚后对外仍是完整旧版；同一批字节重复上传不增批次、版次或交易。

复现：

```sh
.venv/bin/python -m pytest tests/test_weekly_close.py -q      # 20 passed
.venv/bin/python -m pytest -q                                  # 全量 104 passed
.venv/bin/python -m weekly_close demo --workdir weekly_close_demo
# 19 项叙事校验全部 PASS；产物在 weekly_close_demo/out/，证据在 weekly_close_demo/demo-evidence.json
```

## 题面规则 → 实现位置 → 验证

| 题面要求 | 实现 | 测试/证据 |
| --- | --- | --- |
| 多家供应方、旧 XLS 周报 | `weekly_close/xls_reader.py`（`xlrd.open_workbook` 读 `.xls`，保留工作表/行列坐标）；`fixtures.py` 造 ALPHA/BETA/GAMMA 三家 | `test_canonical_reports_parse_with_verified_coverage`；`test_supplier_scopes_are_isolated` |
| 按供应商、服务日、版次区分全量替换与更新明细 | `model.FIELD_ALIASES/META_ALIASES` 识别 `报告类型=全量/更新明细`；`engine.Pipeline._plan_full_scope` / `_plan_detail_scope`；账册键 `(supplier, service_day)`，版次序号 `editions.seq` + 报表 `edition_label` | `test_alpha_monday_v2_...`；`test_detail_update_merges_one_day...` |
| 每份全量有签过的真实覆盖日及页段边界 | `coverage.py`：签署人/签名令牌、SHA-256 记录摘要校验、覆盖日展开、`第N页/共M页`、`页段 Pn`、`页段边界 起始行/结束行`；无标记时按工作表兜底为页段 |  canonical 四个合格全量 `complete=True, digest_verified=True`；`test_canonical_reports...` |
| 补送区域只交空白第一页、无完整覆盖证明 → 不能撤账 | 覆盖门 `CoverageProof.complete`；不完整全量在 `Pipeline.process_file` 直接 `reject`，不开事务、不写版次/指针 | `test_blank_first_page_supplement_is_rejected_and_cannot_cancel`；demo 检查 `blank_supplement_rejected`、`blank_did_not_cancel_beta_r3` |
| 签明完整周一新件：A 消失、B 改值、原周二 C 仍可查 | 全量替换只对 `coverage_scope_days`（实际声明覆盖日）做集合差：范围内缺席→`cancel`，同 ID 字段差异→`correct`，新 ID→`add`；周一 v2 只覆盖 `2026-12-07`，周二 `2026-12-08` 指针不动 | `test_alpha_monday_v2_replaces_only_monday_and_keeps_tuesday_c`；demo 19 项检查 |
| 尾部总计碰巧有像交易号的字符串，被仓库当成实收 | `model.find_txn_like`（TXN 前缀/10 位以上数字/字母+6 位数字）；`xls_reader` 把总计行分类为 `tail_total`，字符串只进 `lookalike_cells` 与行级 `Rejection(tail_total_lookalike_string)`，绝不生成 Record | `test_transaction_like_detection`、`test_normal_record_ids_are_not_transaction_lookalikes`、`test_reconciliation_accounts_every_row_and_tie_out_totals`；demo `tail_total_lookalikes_excluded`、`no_txn_like_string_in_ledger` |
| 出件要有真实新增/更正/撤销/拒绝范围 | `report.render_outgoing_markdown` / `outgoing.json`：一、新增；二、更正（旧→新+变更字段+双坐标）；三、撤销（含原账坐标与新件依据）；四、批次级+行级拒绝；五、重复；六、覆盖与替换日；七、当前版本 | `weekly_close_demo/out/outgoing.md`；`test_cli_demo_command_runs_and_writes_evidence` |
| 尾部总计位置与普通记录能从原件逐条对账 | `reconcile.build_reconciliation` 重新读取源 XLS，逐行给处置（`ledger_add/correct/unchanged`、`tail_total_excluded...`、`page_segment_boundary` 等），并把总计数值按普通记录重算 tie-out；输出 `reconciliation.md/json` | `test_reconciliation_accounts_every_row_and_tie_out_totals`；`weekly_close_demo/out/reconciliation.md`（`全局校验：全部通过`） |
| 中断后对外仍看到完整旧版 | 批次所有写操作在单个 SQLite 事务（`store.LedgerStore.transaction`）；版次快照/发布视图用临时文件+`os.replace` 原子写；`fault="before_commit"` 注入中断并回滚；发布文件与指针均停留在旧版 | `test_interrupted_commit_leaves_complete_old_version_visible`；demo `interruption_keeps_old_monday_version`、`interruption_keeps_tuesday_C` |
| 重复上传同一批不增加版次或交易 | 批次以文件 SHA-256 为主键去重；命中已处理指纹直接返回 `duplicate`，不写任何表；显式批次号冲突另拒 | `test_duplicate_upload_does_not_increase_editions_or_transactions`；CLI 测试；demo `duplicate_is_noop`、`duplicate_no_new_edition_or_batch` |
| 新版充分确证时才换掉实际覆盖的日 | 覆盖门 + 按声明日逐 scope 提交；未证明完整一律拒绝；只切换被覆盖日的指针，其它日保留 | 同上 A/C 用例；`weekly_close_demo/out/outgoing.md` 第六、七节与 `state/published/*.json` |

## 目录与入口

```
weekly_close/
  model.py        别名/归一化、日期解析、交易号形似检测、摘要、JSON 化
  types.py        Coord/RowFact/Record/TailTotal/CoverageProof/ParsedReport
  biffwriter.py   纯标准库写真实 .xls（OLE2/CFB + BIFF8：SST/LABELSST/NUMBER）
  xls_reader.py   xlrd 读取、元数据/表头/页段/总计分类、坐标保留
  coverage.py     覆盖证明裁决、页段提取、摘要核验
  store.py        SQLite 账册（batches/editions/edition_records/pointers/events）、
                  幂等指纹、单事务提交、原子快照与发布视图、故障注入
  engine.py       Pipeline：全量/明细计划、add/correct/cancel/reject 派生、RunReport
  reconcile.py    原件逐条对账 + 总计 tie-out + Markdown
  report.py       出件 outgoing.json/md、published_view.json
  fixtures.py     题面 canonical 六份 .xls 的数据与版式
  scenario.py     脚本化完整叙事（基线→空表拒绝→中断→新版→重复→明细）+ 证据
  cli.py          python -m weekly_close {demo,fixtures,run,reconcile,status}
tests/test_weekly_close.py   20 个测试（含 3 个 CLI 子进程测试）
weekly_close_demo/           已生成的冻结证据：inbox/*.xls、state/、out/、demo-evidence.json
```

## 命令用法

```sh
# 1) 一键复现题面叙事（生成夹具 + 分阶段处理 + 中断/重复 + 全部产物与证据）
.venv/bin/python -m weekly_close demo --workdir weekly_close_demo

# 2) 只生成 canonical XLS 夹具（含 order.txt 处理顺序）
.venv/bin/python -m weekly_close fixtures --dir weekly_close_fixtures

# 3) 处理任意收件目录（目录内 order.txt 可指定顺序；否则按 mtime+文件名）
.venv/bin/python -m weekly_close run --inbox <inbox> --state <state> --out <out>
#    产物：<out>/outgoing.{json,md}、reconciliation.{json,md}、published_view.json

# 4) 对已有账册重建逐条对账
.venv/bin/python -m weekly_close reconcile --state <state> --out <out>

# 5) 查看当前对外发布的 (供应方, 服务日) 版本
.venv/bin/python -m weekly_close status --state <state> [--json]
```

Python API：

```python
from weekly_close import Pipeline, parse_report, build_reconciliation, write_run_artifacts

report = parse_report("path/to/supplier_weekly.xls")
print(report.coverage.complete, report.coverage.reasons)
print([(r.record_id, r.service_day, r.coord.label()) for r in report.records])

with Pipeline("state_dir") as pipe:
    outcome = pipe.process_file("path/to/supplier_weekly.xls")  # 或 pipe.run_inbox("inbox")
    recon = build_reconciliation(pipe)
```

## 输入 XLS 版式约定（解析器宽松识别）

解析器不依赖固定模板，按标签别名 + 表头别名 + 行形态识别；canonical 夹具采用如下约定，
评审可用自己的真实夹具直接跑 `run`/`parse_report`，或按此约定造数：

- 元数据块（表头上方，`标签：值` 单格或左右相邻）：
  `供应方`、`报告类型`（含“全量/full”→全量；含“明细/更新/delta”→明细）、
  `版次`、`批次`、`父版次`（明细）、`覆盖服务日`（`2026-12-07` 或 `2026-12-07至2026-12-08`）、
  `总页数`、`签署人`、`签署摘要`（64/40/32 位十六进制 SHA 摘要，对规范记录行计算）。
- 页段标记行：`【页段 P1/共2页】覆盖服务日：2026-12-07；页段边界：起始行 11，结束行 14`，
  也识别 `第1页/共2页`、`PAGE 1`、独立工作表作为页段兜底。
- 表头列别名：记录号（记录号/单号/交易号/流水号/订单号/编号/ID…）、服务日、区域、
  品名、数量、金额、单价、备注、操作（明细可用 `更正/撤销/删除`）。
- 尾部总计行：首列或前三列出现 `合计/总计/小计/尾部总计/本页合计/total…`（允许
  `总计（元）` 这类注释后缀）；该行所有单元格照常保留坐标，其中疑似交易号字符串只作排除证据。
- 日期支持 Excel 序列值（按 workbook `datemode`）、`YYYY-MM-DD`、`YYYY/MM/DD`、
  `YYYY年M月D日`、`YYYYMMDD`。

## 关键语义口径

- **全量替换的作用域 = 该文件覆盖证明中真实声明的服务日集合**（逐日 diff）。
  声明了但没有任何记录行的服务日会判覆盖不完整并整批拒绝。
- **更新明细**按 `(供应方, 服务日)` 合并进当前版次：存在即按字段 diff 出更正，
  新 ID 为新增，`操作=撤销/删除` 才产生撤销；不会因文件未提及某记录而删除它。
- **版次**：每个 `(供应方, 服务日)` 每接受一个新批次分配单调 `seq`，并保留报表自带
  `版次` 标签（如 `v1/v2`）；重复指纹不分配任何新版次。
- **对外可见性**：`state/published/<供应方>__<服务日>.json` 是指针的原子发布快照；
  崩溃恢复后以 SQLite 指针为准，`reconcile`/`status` 可随时重建审计与视图。
- 账册与产物均为本地文件/SQLite，无外部服务依赖；测试只用仓库内生成的 XLS 与 `tmp_path`。

## 本次实际验证记录

- `.venv/bin/python -m pytest tests/test_weekly_close.py -q` → `20 passed`。
- `.venv/bin/python -m pytest -q` → `104 passed`（仓库原有 84 项 + 新增 20 项）。
- `.venv/bin/python -m pytest -q -o addopts= tests/test_xldate.py tests/test_cell.py tests/test_inspect.py`
  → `17 passed`（`.feedback/README.md` 的本地基线）。
- `.venv/bin/python -m weekly_close demo --workdir weekly_close_demo` → 退出码 0，
  `demo-evidence.json` 中 19 项叙事检查与 `reconciliation_all_checks_passed=true`。
- 冻结产物：`weekly_close_demo/out/outgoing.md`（四范围 + 覆盖/重复/中断视图）、
  `weekly_close_demo/out/reconciliation.md`（逐行坐标对账 + 总计复核）、
  `weekly_close_demo/state/ledger.db`、`state/versions/*.json`、`state/published/*.json`。
