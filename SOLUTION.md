# GSB1109-PERSONAL-62969 签约达成率工作簿 — 交付说明

本目录是对任务书全部条款的可运行实现：一个**版本化、可继续追加、公式缓存与离线缓存同源对账**的签约月达成率工作簿系统，基于仓库自带的 xlsxwriter 生成真实 `.xlsx`，领域引擎与离线读取只用 Python 标准库（校验时可选 openpyxl 交叉读取）。

## 一、任务书结论的落位

| 任务书事实 | 产物中的确定值 | 位置 |
| --- | --- | --- |
| 一月原为 1/2，二月为 0/1 | R1：`2026-01=1/2`（可统计）、`2026-02=0/1`（有资格未签约） | `deliverables/releases/R1-initial/GSB62969_case1_initial_R1.xlsx` 的「月度汇总」第 5–7 行 |
| 签成资格后来归入二月；二月原资格批准退出；新版 0/1 与 1/1 | R2-MOVE（更正 A·迁走签约）：`2026-01=0/1`、`2026-02=1/1` | `deliverables/releases/R2-move/GSB62969_case2_correction_move_R2A.xlsx` |
| 另一份晚更正（改新版分母适用的资格范围）各自使月率正确 | R2-SCOPE（更正 B·范围更正，签约不迁版）：同样 `0/1` 与 `1/1` | `deliverables/releases/R2-scope/GSB62969_case3_correction_scope_R2B.xlsx` |
| 有资格未签约 vs 完全无可用资格不得都显示 0 | 二月 R1=`0/1`（0%，黄态）；三月=独立状态「无可用资格·无从统计」，率显示 `—`（灰态），不是 0 | 各簿「月度汇总」B/F 列与 `cache_*.json` 的 `status` |
| 收班真实撤回使两区域挂同一名额；最终版标待核并保前版 | R3：二月状态与率均为「待核」，争议 `CF-R3-001`；「前版留存_R2M」页 + `releases/R3-pending/previous/` 原样保存 R2 工作簿与缓存 | `deliverables/releases/R3-pending/GSB62969_case4_withdraw_pending_R3.xlsx` |
| 可继续追加明细；追加后汇总可对账 | 主册含 2026-04 追加批次（`append_batch_2026-04.json`），四月 `1/2`；公式预留 200 行区间 | `deliverables/master/GSB62969_master_appendable.xlsx` |
| 十万资格、两月更正、触达 <1/4、额外内存 ≤160 MiB | 实测触达 27,000/156,000=**17.31%**；更正进程额外峰值 **27.06 MiB**（绝对峰值 53.86）；其它十月汇总不变 | `deliverables/bench/bench_result.json`、`GSB62969_large_100k_*.xlsx` |
| 离线缓存与追加后工作簿按各自发行取得 | 每个发行目录一份 `cache_<release>.json`，中央 `deliverables/cache/` 与 `manifest.json` 索引；主册缓存独立 | `deliverables/cache/manifest.json` |

## 二、目录与产物

```
gsb_signing/                 实现包（纯 Python，依赖 xlsxwriter）
  domain.py                  领域引擎：稳定身份/版本解析、范围优先级去重、四状态月统计、争议检测、指纹
  scenarios.py               四个案例 + 主册追加批次的完整版本化数据（与任务书数字一一对应）
  workbook.py                xlsxwriter 工作簿构建（10~11 个页签、公式+缓存值、状态色、对账页）
  xlsx_stream.py             标准库 xlsx 流式读取（共享字符串/inlineStr/公式 <v> 缓存、iterparse 大行）
  cachestore.py              发行离线缓存 JSON 与 manifest
  bench.py                   十万档流式生成 + 两月定向更正 + RSS/触达计量（含子进程入口）
  build.py / cli.py          一键构建编排 / 命令行（build-all、reconcile、cache-show、bench）
build_solution.py           根入口：构建全部产物（含基准）
verify_solution.py           独立校验：约 90 项断言，产出 reports/verification_report.{json,md}
deliverables/
  releases/R1-initial/       初版发行工作簿 + cache_R1-initial.json
  releases/R2-move/          更正 A（迁签约）工作簿 + 缓存
  releases/R2-scope/          更正 B（范围适用）工作簿 + 缓存
  releases/R3-pending/       待核版工作簿 + 缓存 + previous/（R2 前版工作簿与缓存快照）
  master/                    可追加主册（含四月追加）+ cache_master_latest.json + append_batch_2026-04.json
  cache/                     全部发行缓存副本 + manifest.json
  bench/                     100k 归档簿、更正簿、bench_result.json、bench_correct_result.json
  reports/                   build_summary.json、verification_report.json/.md
```

## 三、核心规则（与任务书条款的对应）

- **稳定身份 + 版本链**：资格 `QUAL-*`、签约 `SIGN-*` 身份不变；更正只追加 `version+1` 的不可变记录。每个发行视图按身份取当前最大有效版本；草稿（如 `CORR-SCOPE-002-DRAFT` 的 v2）被引擎跳过，只留在「版本与更正」审计页，**不进入正式汇总页**。作废同样留痕：R2 线的 `SIGN-VOID-001` 保留 v1（原签，纸件 `PAPER-SIGN-VOID-001`）与 v2（作废批准 `ZF-2026-004`），当前有效版不占分子，一月仍为 0/1，原记录可追。
- **更正重发不增件**：每条更正带幂等键（`IDEM-CORR-GZ-2026-001` 等）；重发行记录为「幂等忽略：不增件、不追加版本」。`verify_solution.py` 还模拟追加一条同身份同版本的重复行，断言规范名额数与指纹不变。
- **复制副本剔除**：R2-MOVE「签约明细」保留一条复制粘贴的 `SIGN-0001@v1` 副本（行类型=复制副本（不计入）），规范投影只认当前有效 v2，因此不会出现「两个业务月都计它」。
- **跨部门签收与范围优先级**：一个 `(业务月, 资格ID)` 永远是一个名额；多区域签收按经批准的优先级（总部 1 < 华东 2 < 华西 3 < 部门级 4/5）选唯一胜出者，失败主张进 `excluded_rows`/对账说明。R1 的 `QUAL-JAN-001` 有华东 `SIGN-0001` 与华西 `SIGN-0002` 两份签收，一月仍为 1/2。
- **两份晚更正的不同机制**：A 签发新的签约有效版（`SIGN-0001/0002@v2` 归属二月，原始签订日与 v1 纸件保留），同时 `QUAL-FEB-001@v2` 经批准退出；B 不重发签约（`SIGN-0001/0002` 仍为 v1、归属月仍显示一月），只把资格适用范围修订到 `RANGE-V2`、将名额计入二月，并使旧范围 `RANGE-V1` 下的 `QUAL-FEB-001` 不再进入新版分母。两条路径各自得到 0/1、1/1。
- **状态四分流**：`achieved` / `zero_signed`（0/n）/ `no_qualification`（`—`，独立状态）/ `pending_review`（待核）。汇总页 B 列状态与 F 列分数均为公式，缓存值由同一引擎写入；工作簿默认 `fullCalcOnLoad=1`，Excel 首次打开即全量重算且与缓存一致——根治「第一次打开与随后重算不一致」。
- **待核与前版**：R3 中收班真实撤回 `WD-SHIFT-003` 撤回华东专属优先级 `PRIO-EXCL-EAST`，使 `QUAL-R3-SHIFT` 被华东 `SIGN-R3-EAST` 与华西 `SIGN-R3-WEST` 同时挂接；引擎判定 `DUAL_REGION_SAME_QUOTA`，该名额不计数，二月正式率显示「待核」，整版 `release_status=pending_review`；R2-MOVE 的汇总以「前版留存_R2M」页、`previous/` 快照和 `cache_R2-move.json` 三种形式保留。
- **纸件可回查**：「签发台账」逐张登记纸件编号、当时月率快照（如 `PAPER-SUM-R1` 的 `2026-01=1/2；2026-02=0/1`）、原值明细、有效业务月与日期范围、范围版本与状态；更正不改写旧纸件记录。

## 四、离线对账（保存后的汇总可直接对账）

工作簿「月度汇总」的分母/分子/状态/率全部是公式且带与引擎一致的缓存值；「对账」页把公式缓存、引擎独立值、离线缓存值并排，并以差异公式恒为 0、结论公式输出「对账一致」。

```sh
# 方式 1：内置 CLI（标准库解析 <f>/<v>，无需 Excel/openpyxl）
.venv/bin/python -m gsb_signing.cli reconcile \
  --workbook deliverables/releases/R2-move/GSB62969_case2_correction_move_R2A.xlsx \
  --cache    deliverables/releases/R2-move/cache_R2-move.json

# 方式 2：openpyxl 离线读取端
python3 - <<'PY'
import openpyxl
wb = openpyxl.load_workbook("deliverables/releases/R2-move/GSB62969_case2_correction_move_R2A.xlsx", data_only=True)
ws = wb["月度汇总"]
for r in range(5, 8):
    print(ws.cell(r,1).value, ws.cell(r,2).value, ws.cell(r,3).value, ws.cell(r,4).value, ws.cell(r,6).value)
PY

# 方式 3：查看任意发行缓存
.venv/bin/python -m gsb_signing.cli cache-show deliverables/cache/cache_R3-pending.json
```

每个 `cache_*.json` 含 `release_id`、`release_status`、`fingerprint`（规范参与行哈希）、逐月 `denominator/numerator/rate_text/status`、`participating_slots`（每个去重名额的胜出签约与全部主张）、`excluded_rows`、`conflicts`；R3 缓存另含 `previous_release`。

## 五、继续追加明细

- 在 Excel 中打开主册，向「资格台账」「签约明细」末尾按列追加：新资格用新 `QUAL-*` 稳定 ID；对既有身份更正时**不要复制行改数**，而是追加 `version+1` 的新版本并填更正单号/幂等键；汇总公式区间已预留 200 行，重算即纳入。
- 程序化追加示例即主册四月批次：`deliverables/master/append_batch_2026-04.json` 是原始载荷，由 `gsb_signing.scenarios.apply_april_append` 应用并重建主册与缓存（只增不改历史）。
- 一键重建全部产物：`.venv/bin/python build_solution.py`（约 12 秒，含十万档基准）；快速重建小案例：加 `--skip-bench`。

## 六、十万资格规模验证

`gsb_signing.bench` 用 `xlsxwriter` `constant_memory` 流式写出 100,000 个资格（12 个月、每月均有 `EVID-BIG-*` 签发证据，另含 56,000 签约行及 Jan/Feb 跨区域重复签收），再由独立子进程以 `xml.etree.iterparse` 流式装入归档、仅对 2026-01/2026-02 做优先级去重更正并流式写出更正簿。实测（本机 macOS / Python 3.12，数值以随附 `bench_result.json` 为准）：

- 触及明细 27,000 行（两月资格 16,668 + 两月签约 10,332）/ 全档 156,000 行 = **17.31%，不到全档四分之一（25%）**；
- 更正进程 RSS 基线 26.80 MiB、峰值 53.86 MiB，**额外峰值 27.06 MiB ≤ 160 MiB**（多次运行余量稳定）；
- 其余 10 个月分母/分子更正前后完全一致；Jan/Feb 重复名额被去重（Jan 签约行 5,333→名额 4,666；Feb 4,999→4,666）；
- 归档簿约 5.9 MB、更正簿约 6.1 MB，生成约 3.8s、更正约 9.7s。

复跑：`.venv/bin/python -m gsb_signing.bench run --rows 100000`（或 `build_solution.py` 全量）。

## 七、自检

```sh
.venv/bin/python verify_solution.py        # 标准库全量断言，写 reports/verification_report.md
python3 verify_solution.py                # 若系统 Python 有 openpyxl，追加第三方读取交叉验证
```

校验覆盖：5 本工作簿逐月公式缓存数字、缓存对账、页签完整性、稳定 ID/版本链/纸件/更正关键词、范围更正机制差异、跨部门去重、幂等重发、R3 冲突与前版留存、manifest、十万档阈值与更正簿一致性、本文档覆盖度。
