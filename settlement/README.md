# settlement — 结算同版双读者出口（GSB1109-PERSONAL-63136）

同一份结算版本同时服务两个读者：

- **机器端**：cattrs 序列化的结构化记录 `原件号 / 整数金额 / 备注`（JSON，可经 cattrs 回读）。
- **兼容端**：UTF-8 文本，旧工具把每个物理行读作一条 `原件号|整数金额|备注`；竖线是固定分隔，备注没有续行或转义语义。

本包是题面叙述的可执行实现与验收规格，只依赖标准库、`attrs`、`cattrs`。

## 运行验收

```sh
# 端到端叙述演练：打印 61 项检查的中文流水，全部通过时退出码 0
.venv/bin/python -m settlement

# 持久化到指定状态库目录（便于人工检查产物）
.venv/bin/python -m settlement --state-dir /path/to/store

# 完整 pytest 规格（本环境未装 pytest-benchmark，需覆盖仓库默认 addopts）
.venv/bin/python -m pytest -q -o addopts= \
  tests/test_gsb1109_personal_63136_settlement.py
```

测试覆盖 21 个用例（含参数化），包含并发领取期间切换官方版本的原子性测试。

## 模块结构

- `settlement/contracts.py` — 出口规则与兼容合同版次：`machine-record-v1`、`legacy-line-v1`（LF、无尾换行）、`legacy-line-v2`（物理行语法不变，约定最终换行）；`TextContract.encode_line` 拒绝备注/原件号中的换行与竖线，错误码如 `newline_in_note`、`pipe_in_note`。
- `settlement/model.py` — `SourceItem`（含源修订号）、`SignatureSheet`、`MachineRecord`；机器通道的 cattrs 编解码与整包编解码。
- `settlement/legacy.py` — 旧工具语义模拟器：按物理行切分、每行必须恰有三个竖线字段、金额必须为整数；用于证明成品“可直接导回”以及带换行材料为何在第 3 个物理行失败。
- `settlement/store.py` — 文件状态库：SHA-256 内容寻址不可变 blob、原子 JSON 落盘（临时文件 + `os.replace` + 目录 fsync）、artifact/failure/sheet/run/release/recovery 记录、`official.json` 官方指针、`claims.jsonl` 领用审计、`fcntl` 咨询锁、持有文件句柄的下载对象、校验和损坏注入与校验。
- `settlement/service.py` — `SettlementService` 门面：签单合并、按缓存键复用/转换、双通道发布门、官方读取口、单条回读、证据查询、恢复报告、重复领用。
- `settlement/demo_data.py` — 题面固定数据：R1、`SHEET-R2-INIT`（M02=`北仓\n已复核`，真实换行）、`SHEET-R2-FIX`（仅 M02 改为单行 `已复核`）、`SHEET-S3`（M03 修订 `rev-2→rev-3` 内容相同、文本合同升 v2）与逐字期望文本。
- `settlement/scenario.py` / `settlement/__main__.py` — 题面时间线的可运行演练与检查记录。
- `tests/test_gsb1109_personal_63136_settlement.py` — 固化全部不变量的 pytest 规格。

## 核心机制

**复用键**：`通道|原件号|源修订号|出口规则版次`。

- 键命中且出件校验和完好 → `reused`，不调用编码器（服务内 `conversion_log` 记录真实编码调用，测试据此证明补签只转换 M02）。
- 源修订变化（M03 `rev-2→rev-3`，即使显示内容碰巧相同）→ 新键，必须重新产生机器记录；旧 `MachineRecord` 仍按旧修订留档，但 `machine_evidence("M03", "rev-3")` 在新转换前为 `None`，不能充作新修订已核证据。
- 兼容合同版次变化（M01 `legacy-line-v1→v2`）→ 文本键变化，旧 v1 行不被复用，按 v2 真实重新产生新 artifact；机器规则未变且源修订未变 → 机器出件沿用。

**发布门与单一官方指针**：`submit_sheet` 只产生运行（`Run.state = complete|blocked`）并把发布单置为 `pending`（待发布），绝不因机器通道成功而自动正式化。`publish` 必须通过 `inspect_release`：所有单条/整包出件校验和完好、机器整包经 cattrs 回读与源一致、文本整包经旧工具语义回读与源逐条一致。通过后先原子写发布单 `published`，再原子替换 `official.json`——这是唯一的读者可见切换点。R2 首次尝试时 M02 文本失败，因此 R2 停在“待发布”，官方两个入口继续交付同一版 R1。

**不可变快照与下载句柄**：blob 内容寻址且正常流程不删不改；下载句柄直接持有 blob 文件描述。官方指针从 R1 切到 R2 后，此前打开的 R1 句柄仍可读到完整 R1 字节（场景与测试均先读前缀、切换后读剩余并比对校验和）。

**损坏隔离与恢复**：`inspect_release` 发现校验和/回读问题后，`publish` 把对应新发布置为 `pending_verification`（待核）且不动官方指针；已发布的 R1/R2 照常读取。`recover` 在锁内逐项核对期望出件：完好记 `reused`，缺失/损坏则按源快照与规则版次重新产生（新 artifact id、`produced_by="recovery"`、旧 id 记入 `previous_artifact_id`），再重建损坏的整包，输出含每条目出处的 `RecoveryReport` 并持久化 `recoveries/Rx-NN.json`。报告可在“一次恢复”中同时查到复用与重新产生的出件；换新服务实例指向同一状态库即可完成恢复（进程重启语义）。重复领用只追加审计事件并返回同一 artifact，不产生新出件、不改变发布状态。

## 题面要求 → 验证位置

| 题面要点 | 实现 | 测试/演练 |
| --- | --- | --- |
| 旧工具每物理行一条 `id\|金额\|备注`，无续行/转义 | `contracts.py`、`legacy.py` | `test_v1_contract_emits_exact_quoted_lines`、`test_old_tool_detects_broken_physical_lines_from_newline_note` |
| R1 两份成品均可读 | `demo_data.SHEET_R1` + 发布 | `test_canonical_narrative_scenario_passes` 阶段 1 |
| R2 三条机器记录合法，M02=`8`/`北仓\n已复核` | `model.py` cattrs | `test_r2_machine_ready_but_board_keeps_r1_official` |
| 机器成功不得把 R2 自动列正式，兼容下载仍给 R1 | `submit_sheet` 不发布；`board()` | `test_r2_machine_ready_but_board_keeps_r1_official` |
| R2 机器成品可查为待发布 | release/run/artifact 持久化 + 看板 | 同上；场景阶段 2 |
| M02 兼容失败、`M01\|12\|北仓`、`M03\|0\|复核`、规则版次独立回读 | `run_text_readback`、`ConversionFailure` | `test_r2_per_item_results_and_rule_version_are_independently_readable` |
| 批准单行 `已复核` 的新 M02 后旧读口给 `M02\|8\|已复核`，机器口同值 | `SHEET_R2_FIX` 合并 + 发布 | `test_supplementary_signature_only_reconverts_m02` |
| 原带换行待发布材料仍可查 | RUN-R2-1 失败证据 + `SHEET-R2-INIT` 留档 | 同上尾部断言；场景阶段 3/6 |
| 恢复/重复领用无半版；已开 R1 下载能读完 | 原子指针、不可变 blob、句柄 | `test_open_r1_download_remains_readable_after_r2_publish`、`test_concurrent_claims_during_official_switch_never_serve_half_version` |
| 补签只改 M02，M01/M03 同对象同规则不重复转换 | 复用键 + 合并语义 + `conversion_log` | `test_supplementary_signature_only_reconverts_m02` |
| 另单 M03 修订变内容同、M01 合同版次变 | `SHEET_S3`、v2 合同 | `test_second_sheet_binds_evidence_to_revision_and_contract` |
| 旧机器记录不能充新 M03 已核证据；M01 机器沿用、文本按新合同真输出 | 键含修订/规则；`machine_evidence` | 同上 |
| 一次恢复查到复用与重新产生 | `RecoveryReport` 持久化 | `test_corruption_of_new_release_is_isolated_and_recovery_reports_mixed`、`test_corrupted_text_bundle_is_regenerated_while_items_reused`、`test_repeated_recovery_is_idempotent_and_all_reused` |
| 损坏只让对应新发布待核 | 发布门状态迁移 + 官方指针不动 | `test_corruption_of_new_release_is_isolated_and_recovery_reports_mixed` |
