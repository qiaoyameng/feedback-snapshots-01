# Huey 日报交接入口（Daily Report Handoff）

本目录在 Huey 3.5.4 之上实现了题面要求的「Huey 日报交接」子系统：
操作员与晨班周期任务两种触发共用一条可审计的日报流水线，交接入口
可以核对**真实任务动作、可读日报成品与来源回执**，并提供覆盖两种
触发的回归套件。

规范实现位于 `huey/contrib/daily_handoff/`，另有顶层别名包
`dailyhandoff/` 与兼容模块 `daily_report.py`、`huey/contrib/daily_report.py`。

## 题面不变量与落点

| 题面要求 | 实现位置 | 回归用例 |
| --- | --- | --- |
| 操作员可指定批名；周期任务从设置得到默认「晨班」；两条都显示晨班但只有操作员已发布 | `settings.py`、`service.py`（批名解析区分 `explicit` / `settings_default`）、`scenario.py` 的 O1/P1 | `test_full_scenario_has_exact_run_ledger` |
| 周期任务过前置检查后在写盘前停止；旧网页误列为成品来源 | `service.py` 的 `stop_before_write` 检查点；`ledger.py` 的严格 `source_entries()` 与 `naive_name_based_sources()` 对照；`web.py` 对照区 | `test_periodic_default_name_and_stop_point_queryable_without_publish`、`test_web_dispatch_renders_truthful_handoff` |
| 交接入口可查真实任务动作、可读日报、来源回执 | Huey 信号接收器写 `huey_signal` 事件；`ledger.py` 查询 API；`cli.py` 的 `actions/report/receipts/sources`；`web.py` 页面与 `/api/*` | `test_published_report_traces_to_operator_params_and_real_artifact`、`test_cli_query_entry_points`、`test_web_dispatch_renders_truthful_handoff` |
| 已发日报追到操作员原参数与真正成品 | 来源回执 `original_params` 逐字保存；成品 Markdown 落盘 + SHA-256 校验；来源条目三要素（成品+回执+发布）齐备 | `test_published_report_traces_to_operator_params_and_real_artifact` |
| 周期默认名与停止位置可查询，仍无发布关系 | `RunView.batch_source/stop_point`、`source_audit().excluded_runs`、CLI `runs/audit`、网页排除区 | `test_periodic_default_name_and_stop_point_queryable_without_publish` |
| 同逻辑出件号后来以默认设置重新领取且确已发布，新出件有独立来源；先发日报与失败回执保留 | `scenario.py` P3（attempt 2）；发布/回执/成品均按运行独立 ID；台账只追加 | `test_same_issue_reclaim_creates_independent_source_and_keeps_history` |
| 显式空白批名按原规则拒收，不伪造默认晨班 | `settings.validate_explicit_batch_name`；入口同步拒收并写 `submission.rejected`（保留原始空白值） | `test_blank_explicit_batch_rejected_without_forging_default`、`test_blank_batch_rejected_inside_huey_task_records_error_action` |
| 周期本地成品可读为日报 17D，登记端未签收；同号请求到来后实际发布仍只有一次 | `registry.py` 签收丢失故障；P2 停在 `after_write_no_signoff`；同 `run_id` 重复投递幂等守卫 | `test_duplicate_same_number_request_after_missing_signoff_keeps_one_publish` |
| 两次周期调度逻辑日期不同，默认名都为晨班；尝试编号/成品/发布各自可查 | 两个 `logical_date` 的周期运行与 `attempt_no`；稳定排序 + 按 ID 聚合 | `test_two_periodic_dates_are_distinct_and_survive_reorder_and_reopen` |
| 调换结果顺序或重开查报后区别仍可核对 | `events.jsonl` 追加事件流重放；查询按序号/ID 稳定排序；`HandoffStore.open()` | `test_two_periodic_dates_..._reopen`、`test_full_scenario_facts_survive_reopen_and_result_reorder`、`test_render_html_is_self_contained_and_order_independent` |
| 一组覆盖两种触发的回归 | `huey/tests/test_daily_handoff.py`（15 个用例，含 CLI 子进程与网页路由） | 全部 |

## 快速运行

依赖仅需 pytest（仓库 `.feedback/requirements.txt` 已锁定）与 Huey
本体（无 redis/peewee 等可选依赖）：

```sh
.venv/bin/python -m pytest -q -o addopts= huey/tests/test_daily_handoff.py
# 与本地基线一起跑：
.venv/bin/python -m pytest -q -o addopts= \
  huey/tests/test_serializer.py huey/tests/test_signals.py \
  huey/tests/test_daily_handoff.py
```

## 命令行交接入口

```sh
# 1) 确定性回放完整题面事件链，写入 ./daily_handoff_state
python -m huey.contrib.daily_handoff scenario

# 2) 查真实任务动作（只看 Huey 信号可加 --kind huey_signal）
python -m huey.contrib.daily_handoff actions --state-dir daily_handoff_state

# 3) 查运行：默认批名来源、逻辑日期、尝试号、停止位置、发布关系
python -m huey.contrib.daily_handoff runs --state-dir daily_handoff_state

# 4) 读周期任务那份「日报 17D」（同号多份时用 --run 定位）
python -m huey.contrib.daily_handoff report 17D \
  --run RUN-P-20261212-MORNING-1 --state-dir daily_handoff_state

# 5) 来源回执 / 失败回执 / 严格来源 / 审计 / 发布 / 拒收
python -m huey.contrib.daily_handoff receipts --state-dir daily_handoff_state
python -m huey.contrib.daily_handoff sources  --state-dir daily_handoff_state
python -m huey.contrib.daily_handoff audit    --state-dir daily_handoff_state
python -m huey.contrib.daily_handoff publications --state-dir daily_handoff_state
python -m huey.contrib.daily_handoff rejections   --state-dir daily_handoff_state

# 6) 网页交接入口（--scenario 可先回放）
python -m huey.contrib.daily_handoff web --scenario --port 8765
# 也可用仓库根的 ./handoff.py 或安装后的 daily-handoff 脚本
```

所有查询子命令都支持 `--json`；`--state-dir` 可放在子命令前后，
默认取 `$DAILY_HANDOFF_STATE` 或 `./daily_handoff_state`。

网页与 API：

- `GET /`：中文交接页面（严格来源、排除运行与停止位置、全部运行、
  可读日报、回执、真实动作、拒收、旧错误口径对照）；
- `GET /api/state|sources|audit|runs|actions|real-actions|reports|
  receipts|publications|rejections`；
- `GET /report?run_id=...`、`GET /receipt?receipt_id=...`。

路由逻辑在 `web.dispatch()` 中是纯函数，无需监听端口即可测试；
`web.ServerThread` 仅在允许绑定端口的环境启动真实 HTTP 服务。

## Python API

```python
from huey.contrib.daily_handoff import DailyHandoffService, HandoffStore

service = DailyHandoffService('./handoff-state')  # 内含 MemoryHuey 与信号留痕
run_id = service.submit_manual(
    batch_name='晨班', logical_date='2026-12-11', issue_no='17D',
    operator='operator-li', extra_params={'channel': 'console'})
service.drain()                                  # 真实出队并执行 Huey 任务
print(service.source_entries())                  # 严格成品来源
print(service.runs())                           # 聚合运行视图

store = HandoffStore.open('./handoff-state')      # 重开/只读核对
print(store.read_report(run_id=run_id).text)
```

周期触发：

```python
service.trigger_periodic(logical_date='2026-12-12', issue_no='17D',
                         attempt_no=1)           # batch_name=None -> 设置默认「晨班」
service.drain()
service.is_morning_firing(datetime(2026, 12, 12, 8, 0))  # True（crontab 08:00）
```

完整题面场景可直接调用 `run_acceptance_scenario(tmp_path)`，它返回
`ScenarioResult`（含 `service`、固定运行 ID 与计数），回归测试即以此为
骨架。

## 状态目录布局

```
<state_dir>/
  events.jsonl                     # 追加式事件流（唯一真相源，seq 单调）
  reports/                         # 真实日报成品 Markdown（含「日报 17D」标题与元数据）
  receipts/<RECEIPT_ID>.json      # 来源回执 / 失败回执的物化文件
  registry/registration.json       # 登记端收到的领取与签收（外部登记端视角）
```

关键 ID（场景固定，便于核对）：

- `RUN-OP-20261211-17D`：操作员显式「晨班」，`PUB-0001` / `RCP-SRC-0001`；
- `RUN-P-20261211-MORNING-1`：D1 周期默认「晨班」，写盘前停止，`RCP-FAIL-0001`；
- `RUN-P-20261212-MORNING-1`：D2 周期默认「晨班」尝试 1，成品 `ART-0002`
  （日报 17D）可读，签收丢失，重复投递幂等；
- `RUN-P-20261212-RECLAIM-2`：D2 同号重新领取尝试 2，`PUB-0002` /
  `RCP-SRC-0002` / `ART-0003`，独立来源。

## 设计要点

- **严格来源三要素**：只有「磁盘成品（SHA-256 可校验）+ 来源回执 +
  发布记录」指向同一运行时才进入 `sources()`；批名相同或任务执行过
  不构成来源。
- **身份与去重**：运行身份是 Huey 任务 ID（场景中显式给定的 `run_id`），
  同一运行的重复投递走幂等重放；同一逻辑出件号的不同运行（含重新领取）
  各自生成独立成品、回执与发布。发布去重键是运行而非出件号。
- **默认名边界**：设置默认「晨班」只在周期路径（或显式声明使用设置
  默认的重新领取）生效；操作员显式空白批名一律拒收并保留原始值。
- **可重放**：所有查询由 `events.jsonl` 重放聚合，列表排序只依赖
  逻辑日期/尝试号/序号/ID，因此换序、重开、换进程核对结果一致。
