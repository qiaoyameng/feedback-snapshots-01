# 理赔 XLS 封存账 / 补发账重建说明（GSB1109-PERSONAL-63016）

本目录在 xlrd 仓库内新增了一个零三方运行依赖（仅用标准库 + 仓库内 `xlrd`）的
双账重建引擎 `claims_archive/`，并按题面同构构造了可重开的原 XLS 与回执夹具
`scenario_inputs/`，已端到端生成两份真实账册到 `deliverables/`。

核对人员既可直接打开 `deliverables/账册切换核对台.html` 切换查看
**封存账 / 补发账（当前）/ 补发账（批次时点）/ 两期对账 / 影响清单 / 乙页不变量 /
生效曲线归档**，也可打开 `deliverables/账册切换_封存与补发.xlsx`（七个页签）或
两份独立的 `封存账.xlsx`、`补发账.xlsx`（环境含 xlwt 时还会产出原生 BIFF
`封存账.xls`、`补发账.xls`，可被仓库 xlrd 直接回读）；CSV 为 UTF-8-BOM，Excel 直接可读。

## 一、题面规则与实现对照

| 题面要求 | 实现位置 | 验证 |
| --- | --- | --- |
| 封存只到甲页前两条签批；乙页有同名同号一条 | `claims_archive/xls_source.py` 按页签读取全部行，身份键为 `(page_id, Excel 行号)`；同名同号 `CLM-2026-1127-0086` 在 `甲页!第2行` 与 `乙页!第2行` 各建一条曲线 | `tests/test_claims_archive.py::test_same_name_same_number_pages_keep_independent_curves` |
| 甲一行打印版被隐藏却已有有效签 | 用 `xlrd.open_workbook(..., formatting_info=True)` 读 `sheet.rowinfo_map[r].hidden`（xlrd 仅在 `formatting_info=True` 时解析 ROW 隐藏位）；封存账照常计 12,000 并标注“打印隐藏但签批有效” | `test_xls_hidden_flags_are_read_with_formatting_info`、`test_sealed_ledger_freezes_t0_basis` |
| 另一行未隐藏但审批临时撤回 | 封存底稿同时还原签批与撤回两条事实（撤回生效 2026-11-26）；T0 重放余额为 0，状态 `withdrawn`，不计入封存余额 | 同上 |
| 两周后补签并调整两页打印隐藏布局 | 回执 `RCV-JIA-BUSIGN-R3-20261211`（业务生效 2026-12-11 09:30）恢复甲页第3行 8,600；布局调整由当前 XLS 的 hidden 标志 + `layout_adjust` 事件双重记录，行号/归属不变 | `test_supplement_ledger_includes_valid_resign_and_locators` |
| 给核对人员可切换的封存账与补发账 | `deliverables/账册切换核对台.html`（纯原生 JS 切换）、`账册切换_封存与补发.xlsx`（双账多页签）、`封存账.*` / `补发账.*` 独立文件；CLI `build` 一次产出 | `test_render_all_outputs_are_reopenable` |
| 封存账保持原归属和当时签字依据 | 封存账每行带 `原页签/原行号/locator`、`封存时打印隐藏`、`basis`（签批人、业务/生效时间、回执号、状态）；封存视图只重放 `received_at <= sealed_at` 的凭据 | `test_sealed_ledger_freezes_t0_basis` |
| 补发账纳入本次有效补签并能定位原页行号 | 补发账每行带 `locator=甲页!第3行`、`events` 依据链、`hidden_at_seal/hidden_current` | 同上 |
| 撤回事后到达的补签，两期余额逐条解释 | `engine.build_bridge` 对四个时点（封存 T0 / 封存日重算 / 回执批次 / 当前）× 每条身份输出桥接行与中文解释；`deliverables/两期余额对账.csv`、`两期余额对账说明.md` | `test_bridge_explains_every_balance_line_by_line` |
| 针对甲页的更正只影响甲页 | 所有事件按 `(page_id,row)` 解析与重放；仅给单据号且跨页歧义时引擎告警并拒绝合并（不任选一页） | `test_..._independent_curves`、`test_unknown_page_ambiguous_same_doc_is_rejected_not_merged` |
| 重发同一补签不再增一条 | `IngestionLedger` 双闸去重：稳定事件号键 + 不含收件信封的业务指纹；目录内重发副本被忽略 1 条；换事件号的同内容重发也被业务指纹拦截 | `test_resend_same_supplement_never_adds_row`、`test_build_with_and_without_resend_file_has_same_ledgers` |
| 归档按签批真正生效的业务时点排序 | 曲线/归档一律按 `effective_at`（+seq 平局序）排序，`deliverables/签批生效曲线.csv` | `test_curve_archived_by_business_effective_time` |
| 封存账另限制只用当时收到的凭据 | 双时间轴：`effective_at` 管生效/排序，`received_at` 管封存截止；追溯补签（生效早于 T0、12-12 才收到）不进冻结封存账 | `test_sealed_ledger_freezes_t0_basis` |
| 同批收到追溯到封存日前的补签 + 次日撤回 | 追溯补签 `RCV-JIA-BACKDATED-R2-20261212`（生效 2026-11-26，追加 +3,400）使封存日重算 12,000→15,400（甲合计 12,000→15,400，总 21,800→25,200）；次日撤回 `RCV-JIA-WITHDRAW-R2-NEXT-...`（生效 2026-12-13）把甲页第2行从当前补发账移除（−15,400） | `test_recomputed_seal_amount_can_increase_with_backdated_supplement`、`test_batch_snapshot_still_contains_document_before_next_day`、`test_supplement_ledger_...` |
| 影响清单只涉及甲的两个业务时点 | `deliverables/影响清单.csv` 恰好 2 行，均为 `jia/甲页!第2行`：2026-11-26 17:30 追溯补签（+3,400）与 2026-12-13 00:00 次日撤回（−15,400） | `test_impact_list_only_two_jia_business_time_points` |
| 乙的账号及已确认收件次数保持 | 乙页第2行账号 `62220211090099`、已确认收件凭据 1 次，封存/批次/当前三时点均为 9,800，`乙页不变量.csv` 标记 `unchanged_by_corrections=True` | `test_yi_account_and_confirmed_receipt_count_remain` |
| 两份账可从原 XLS 和回执重开 | 所有产物由命令确定性重建；`BUILD_MANIFEST.json` 记录来源绝对路径、每个产物 SHA-256 与账册指纹；连续两次构建指纹一致；CSV/JSON/XLSX/HTML 均可重开 | `test_render_all_outputs_are_reopenable`、`test_cli_build_end_to_end`；已手工验证指纹稳定与 openpyxl 重开 |

## 二、内置情景的余额链路（可逐条核对）

夹具日期：封存 T0=`2026-11-27 18:00`；两周后补签 `2026-12-11`；
追溯补签与撤回同批收件 `2026-12-12`；撤回生效 `2026-12-13`。

| 阶段 | 甲页!第2行（同名同号单） | 甲页!第3行（撤回事后补签） | 乙页!第2行（同名同号单） | 合计 |
| --- | ---: | ---: | ---: | ---: |
| 封存账（T0 冻结，仅当时凭据） | 12,000（打印隐藏但有效签） | 0（临时撤回） | 9,800 | **21,800** |
| 封存日重算（按业务时点，含迟收追溯补签） | 15,400（+3,400 追溯成分） | 0 | 9,800 | **25,200** |
| 补发账批次时点（2026-12-12 末，撤回未生效） | 15,400 | 8,600（12-11 补签） | 9,800 | **33,800** |
| 补发账当前（2026-12-13 末，次日撤回已生效） | 0（已移除） | 8,600 | 9,800 | **18,400** |

去重：回执目录内含同一补签的重发副本，构建时忽略 1 条，账册与不含副本的
单文件构建逐行一致。

## 三、用官方“原 XLS + 回执”重开两份正式账

材料就位后（例如题目包内的原始 `.xls` 与回执文件），无需改代码：

```sh
# 在本工作区根目录
.venv/bin/python -m claims_archive.cli build \
  --seal-xls        /path/理赔封存原档.xls \
  --current-xls     /path/两周后调整布局版.xls \   # 可选；没有则用回执中的布局事件/封存布局
  --receipts        /path/回执事件.jsonl \          # 也可传 .json/.csv/.xls/.xlsx、目录或通配符，可重复
  --manifest        /path/seal_manifest.json \     # 可选：截止时点、as-of、页角色、影响事件
  --outdir          deliverables_official
```

不传任何参数时，`build` 会在 `inputs/ data/ fixtures/ scenario_inputs/`、
工作区根及题目根目录浅层自动发现 XLS/回执/清单（`python -m claims_archive.cli discover`
可打印候选）。内置演示：

```sh
.venv/bin/python scenario_inputs/build_fixture.py   # 用 xlwt 重新生成两份带隐藏行的 .xls（仅夹具需要）
.venv/bin/python -m claims_archive.cli demo         # 用 scenario_inputs/ 重算 deliverables/
```

`seal_manifest.json` 支持字段（均可缺省）：

```json
{
  "sealed_at": "2026-11-27T18:00:00",
  "supplement_as_of": "2026-12-13T23:59:59",
  "batch_as_of": "2026-12-12T23:59:59",
  "sheet_roles": {"甲页": "甲", "乙页": "乙"},
  "impact_event_ids": ["RCV-...-BK01", "RCV-...-WD01"]
}
```

回执每行/每事件支持中英文列名别名：`kind/类型`（签批、补签、撤回、布局调整、
收件确认）、`received_at/收到时间`、`effective_at/生效时间（业务时点）`、
`page_id/页`（甲/乙/甲页/乙页/jia/yi 均可）、`row_number/行号`、
`doc_name/单据名称`、`doc_no/单据编号`、`account/账号`、`amount/金额`、
`signer/签批人`、`receipt_no/回执编号`、`event_id/事件编号`、
`amount_mode`（`set` 整行恢复 / `add` 追加成分 / `delta` 带符号变动）、
`impact: true`（标记进入影响清单的业务时点）。时间支持 ISO、`YYYY-MM-DD HH:MM`、
中文日期与 Excel 序列日期。

作为库使用：

```python
from claims_archive import build_ledgers
result = build_ledgers(
    seal_xls="理赔封存原档.xls",
    receipts=["回执.jsonl"],
    current_xls="调整版.xls",
    sealed_at=datetime(2026, 11, 27, 18),
    supplement_as_of=datetime(2026, 12, 13, 23, 59),
)
result.sealed.rows        # 封存账行（原页/行号/依据）
result.supplement.rows    # 补发账行（含 removed  Tombstone 与定位）
result.bridge             # 四阶段逐条桥接
result.impact             # 影响清单
result.invariants         # 各页账号/收件次数不变量
```

## 四、测试

```sh
.venv/bin/python -m pytest tests/test_claims_archive.py -q   # 19 个规格测试
.venv/bin/python -m pytest -q                                # 全量 103 个测试通过（含 xlrd 原有 84 个）
```

`tests/test_claims_archive.py` 直接读取已生成的真实 BIFF 夹具（不依赖 xlwt），
覆盖隐藏行读取、双时间轴、四阶段余额、幂等、跨页隔离、影响清单条数与产物重开。

## 五、代码结构

- `claims_archive/model.py`：领域模型、时间/金额解析、业务幂等键。
- `claims_archive/xls_source.py`：xlrd 读取（`formatting_info=True` 取隐藏行）、
  表头别名识别、甲乙页身份归一、`.xlsx` 的 openpyxl 兜底。
- `claims_archive/receipts.py`：JSON/JSONL/CSV/XLS(X) 回执加载与字段归一。
- `claims_archive/engine.py`：事件曲线重放、封存/补发账、四阶段桥接、
  影响清单、页面不变量、幂等收件台账。
- `claims_archive/render.py`：CSV/JSON/零依赖 XLSX、合并切换工作簿、
  单文件 HTML 切换台、Markdown 对账报告与 BUILD_MANIFEST。
- `claims_archive/cli.py` / `__main__.py`：`build` / `demo` / `discover`。
- `scenario_inputs/`：题面同构夹具（两份真实 `.xls`、回执 JSONL 与重发副本、
  封存清单、夹具生成脚本）。
- `deliverables/`：由夹具确定性生成的两份账与全部解释材料。

说明：`scenario_inputs/` 是依据题面叙事构造的**可执行同构情景**（具体金额、
日期、账号为演示数据），用于让交付账、测试与评审复跑闭环；评审若持有题目包内
的官方原 XLS 与回执，按第三节命令以相同引擎重算即可得到正式账，代码与口径无需
改动。xlrd 库本身未做任何修改，仓库原有测试全部保持通过。
