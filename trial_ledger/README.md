# trial_ledger

试算（trial）与签收 gated 正式汇总（formal publication）台账，对应
GSB1109-PERSONAL-63106 的业务语义。纯 Python 标准库 `sqlite3` 实现，无第三方依赖。

## 业务不变量

- 试算运行有全局唯一 `run_id`；`name` 只是可读标签，可重复。同名试算（如主试算
  `TR-NIGHT-0001` 的 A=3 与另一份 `TR-NIGHT-0002` 的 A=7）通过 run id、时间戳与
  输入指纹区分。
- 试算结果永远是候选数据；正式发布只读取 `signoff`（A、B 均须存在有效签收）。
  B 的临时值 4 没有签收时，`publish` / `formal-job` 被拦截并写审计，不会产生
  3+4=7 的正式版。
- B 后来确签 5（引用最终输入，区别于临时 4 的输入）；A 的覆盖明细与输入指纹不变，
  已有 `area_check` 按 `(area, input_hash)` 复用。新正式汇总 = 3 + 5 = 8。
- `formal_release` 为只追加版本台账，`formal_change` 记录发布变化；发布按
  `(cycle, 已签收源指纹)` 幂等。重开数据库、重复 recover/publish 不会产生第二个
  6→8 变化：版本链恒为 `[6, 8]`，transition 恰有一条 `(6, 8)`。
- 每个试算出件与正式刊物都在 `artifact` 登记 `provenance_json`，并可通过
  `trace` 回查到 `input_bundle` + `input_line` 原始行。
- 进程退出遗留的 `running` 试算由 `recover_interrupted` 标记为 `exited`；
  已完成的 A=3 试算不受影响、仍可查询。

## 代码 API

```python
from trial_ledger import TrialLedger, run_scenario, seed_initial_state

with TrialLedger("trial_ledger.db") as ledger:
    seed_initial_state(ledger)          # 构造题面初始世界（正式=6，A=3，B 临时=4 未签）
    ledger.night_view("night-20261212") # 夜间分析读者视图（含每片区签收状态）
    ledger.run_formal_job("night-20261212")  # B 未签 -> {"status": "blocked", ...}
    ledger.receive_input("night-20261212", "B", [{"amount": 5}], input_id="IN-B-FINAL")
    ledger.sign_area("night-20261212", "B", 5, signed_by="李工", input_id="IN-B-FINAL")
    plan = ledger.recover("night-20261212")   # 复用 A 核对，发布 8（幂等）
    ledger.formal_history()                  # releases totals [6, 8]
    ledger.trace_formal_release(2)          # 正式 8 的全部输入行
    ledger.verify()                         # 17 项只读验收检查
```

完整端到端场景（含子进程重开、崩溃模拟、编号 JSON 痕迹）：

```python
from trial_ledger import run_scenario
summary = run_scenario(db_path="trial_ledger.db", out_dir="out/gsb63106")
assert summary["ok"]
```

## JSON CLI

```sh
python -m trial_ledger --db trial_ledger.db seed
python -m trial_ledger --db trial_ledger.db view --cycle night-20261212
python -m trial_ledger --db trial_ledger.db formal --history
python -m trial_ledger --db trial_ledger.db publish --cycle night-20261212
python -m trial_ledger --db trial_ledger.db recover --cycle night-20261212
python -m trial_ledger --db trial_ledger.db verify
python -m trial_ledger --db trial_ledger.db trace --artifact ART-FORMAL-2
python scripts/gsb63106_scenario.py          # 生成 15 个编号痕迹 + summary.json
```

CLI 所有命令输出单个 JSON 对象；签收门禁失败返回退出码 2，`verify` 有检查失败
返回 1。`--db` 缺省取 `$TRIAL_LEDGER_DB` 或当前目录 `trial_ledger.db`。

## 测试

```sh
.venv/bin/python -m pytest tests/test_trial_ledger.py -q -o addopts=
```

`tests/test_trial_ledger.py` 含 11 个用例，逐条覆盖题面数字与恢复/重开/同名隔离/
溯源不变量；其中 `test_full_scenario_produces_green_traces` 运行完整场景并校验
`01..15` 痕迹与 `summary.json`。

## 表结构

`input_bundle/input_line`（不可变输入及明细）、`trial_run/trial_result`（试算运行与
片区出件）、`area_check`（按输入指纹复用的核对）、`signoff`（有效签收的部分唯一索引）、
`formal_release/formal_change`（正式版本与变化事件）、`artifact`（出件登记与溯源清单）、
`operation_log`（拦截/恢复/作业审计）、`meta`（schema 与场景标记）。
