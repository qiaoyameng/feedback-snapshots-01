# 班报出件复算方案（aiosqlite）

本目录在 `aiosqlite`（仓库自带源码，`.venv` 已以 editable `.pth` 指向本仓库）之上，
实现题面两幕班报场景的**可复算出件**：旧四列报表原样可读、已发班报冻结、
单工位更正只改本工位口径、跨夏令时回拨按 UTC 归属、缺偏移来件进待核并可补签。

## 一键复算

```sh
# 推荐：仓库自带 Python 3.12 venv（aiosqlite 即本仓库源码）
.venv/bin/python run_demo.py            # 重建库 + 演绎时间线 + 导出件 + 49 项校验
echo $?                                  # 0 表示全部口径校验通过

# 或系统 Python 3.14（已装 aiosqlite 0.22.1）
python3 run_demo.py

# 只对已生成的 output/shift_report.db 复跑校验（不重建）
.venv/bin/python run_demo.py verify
.venv/bin/python -m shiftreport verify

# 回归测试（8 个用例，含端到端与触发器）
.venv/bin/python -m unittest discover -s tests -v
python3 -m pytest tests -q -p no:rerunfailures
```

`run_demo.py` 每次先清空 `output/` 下的生成物并重建确定性数据库；
**永不写入** `data/legacy_shift_report.csv`，因此先前留下的四列 CSV
列名、记录数、内容保持不变（测试会在整轮演示前后比对 sha256）。

## 既有四列 CSV（继续可读）

`data/legacy_shift_report.csv` 就是题面“先前留下的四列 CSV”，表头恰为
`工位,原班号,原事件号,件数`，共 3 行：

| 工位 | 原班号 | 原事件号 | 件数 |
|---|---|---|---|
| A | `周一夜班(A-YE20261207)` | A1 | 3 |
| A | `周一夜班(A-YE20261207)` | A2 | 4 |
| B | `B独立工班(B-YE20261207)` | B1 | 5 |

程序启动时用标准库 `csv` 直接读取、校验表头与逐行内容，原样冻结为已发报表
`R-AB-OLD`；导出的 `output/reports/20261208_旧日报_四列冻结.csv` 与该原件
**逐字节相同**（sha256 `522ea9f4…ec9ea67`，见 `output/manifest.json`）。

## 第一幕：A/B 更正与已发旧报保全

- 原口径：A 周一夜班 `2026-12-07 22:00+08:00` → `2026-12-08 06:00+08:00`
  （UTC `14:00Z` → `22:00Z`），区间为半开 `[start, end)`。
- A1=3 在周二 `00:15+08`（UTC `16:15Z`）；A2=4 在 `05:45+08`（UTC `21:45Z`）。
- B1=5 与 A1 同一 UTC 时刻（`16:15Z`），但归属 B 自有的独立班号
  `B独立工班(B-YE20261207)`，班表与 A 更正完全解耦。
- 更正单 `CR-A-20261208-END0530`（`ZG-A-20261208-01`）仅覆盖当周 A：
  A 夜班有效结束提前到 `2026-12-08 05:30+08`（UTC `21:30Z`）。
  - 当前 A 夜班（班号不变）只保 A1=3；
  - A2=4（`21:45Z ≥ 21:30Z`）移到 `周二白班(A-DAY20261208)`（05:30 接岗）；
  - **恰好落在 05:30 的来件归后班**——由半开区间保证，校验中有边界探针
    （`end` 时刻归下一班、`end-1` 归本班）。
  - B 的记录与合计不动；本次更正的审计 run `RUN-CR-A-20261208` 下
    `audit_log` 的工位分布恰为 `{"A": 3}`，没有任何 B 的新增读写/重算记录。
- 旧报 `R-AB-OLD` 由触发器禁止 `UPDATE/DELETE`；用事件+原班窗重算原口径
  必须复现 CSV 三行（校验 `recompute.ab_orig_matches_issued_old`）。
- 新版出件：`output/reports/20261208_新版日报_更正后.csv`
  （A 两行更正结果 + 从旧报原样携带的 B1 行，逐行带 UTC/班窗/口径追溯列）。

## 第二幕：夏令时回拨、缺偏移待核与补签

场景定在 2026-11-01（美洲时区回拨日），墙钟都显示 `01:30`：

| 事件 | 墙钟 | 明确偏移 | UTC 时刻 | 归属（原口径） |
|---|---|---|---|---|
| C1 | 2026-11-01 01:30 | `-04:00`（回拨前第一次） | `05:30Z` | C 早班 `C跨回拨早班(C-DST-E1)` |
| C2 | 2026-11-01 01:30 | `-05:00`（回拨后第二次） | `06:30Z` | C 后班 `C跨回拨后班(C-DST-L1)` |
| C3 | 2026-11-01 01:30 | **缺偏移** | 无 | 进 `review_queue` 待核，列两个候选实际班 |
| D1 | 2026-11-01 01:30 | `-04:00` | `05:30Z` | D 自有班 `D同墙钟班(D-YE20261031)` |

- 两个已签 `01:30` 按 UTC 排序相差 1 小时，引擎按 `(utc_epoch, event_id)`
  排序且每个原事件独立成行，**不会因墙钟或显示名相同而合并**。
- 更正单 `CR-C-20261101-EARLYCUT` 把 C 早班新截止定在
  `2026-11-01T01:45:00-04:00 = 05:45Z`，严格位于两个 `01:30` 的 UTC
  时刻 `05:30Z` 与 `06:30Z` 之间（校验显式断言该不等式）。
  - C1（`05:30Z < 05:45Z`）在所属范围内保留早班；
  - C2（`06:30Z`）保在后班；中间版报表 `R-C-NEW-CRC1` 冻结这一状态。
  - 本次更正审计 run `RUN-CR-C-20261101` 工位分布恰为 `{"C": 3}`；
    D 的班窗、D1 行、合计均无变化，`corrections` 中无 D 记录。
- 并发读者演示：演示在所有变更前打开一个持有 `BEGIN` 读事务的 aiosqlite
  连接翻阅 `R-DST-OLD`；CR-C 与 C3 补签提交后，该读者的快照仍看到
  C3=`PENDING` 且旧 DST 报只有 C1/C2/D1（见 `verification.json` 的
  `live_concurrency` 6 项）。
- 补签单 `SO-C3-20261101-01` 把原缺偏移件 C3 明确为后一个偏移 `-05:00`
  （UTC `06:30Z`，与 C2 同刻但仍是独立事件行）：
  - 最终确认报 `R-C-NEW-FINAL`：早班 C1=1；后班 C2=1、C3=1，合计 2；
  - `event_history` 同时保留 `SEED`（偏移 NULL/PENDING）与
    `SIGNOFF`（-05:00/CONFIRMED）两段，待核队列置 `RESOLVED`；
  - 当前待核清单为空（仅表头），旧报时点待核清单保留 C3 与两个候选班：
    `output/pending/待核清单_旧报时点.csv`、`output/pending/待核清单_当前.csv`、
    `output/pending/C3补签与待核流水.csv`。

## 独立重开与两次读取

```sh
.venv/bin/python -m shiftreport report R-AB-OLD        # 重开第一幕已发旧报
.venv/bin/python -m shiftreport report R-DST-OLD      # 重开 DST 旧报
.venv/bin/python -m shiftreport report R-C-NEW-FINAL  # 读补签+更正后的确认版
.venv/bin/python -m shiftreport pending                # 待核清单及解决流水
```

`shiftreport.scenario.load_confirmed_view(db_path)` 每次都**新开一个
aiosqlite 连接**读取确认结果；演示连续调用两次并逐字段比对
（`reads.two_independent_views_equal` /
`two_independent_confirmed_reads_equal`），结果落盘于
`output/confirmed_view.json`。

## 数据库与防篡改设计

`output/shift_report.db`（WAL 模式，复算结束时 `wal_checkpoint(TRUNCATE)`）
核心表：

- `stations` / `events` / `event_history`：工位、原事件（含墙钟、偏移、
  UTC 纪元、状态）与变更历史；
- `shift_windows` / `calibers` / `caliber_windows`：不可变班窗与“口径”
  集合；更正只**追加**新班窗（同一 `shift_no` 保留原班号身份）与新口径，
  旧口径与旧窗口原样保留，因此新旧口径都能复算；
- `corrections` / `signoffs` / `review_queue`：更正单（单工位作用域）、
  补签、待核队列；
- `report_versions` / `report_lines`：冻结报表头与明细，
  `UNIQUE(report_id, event_id)` 防止事件在同一报内重复/合并；
  触发器 `trg_report_*_no_update/no_delete` 对改删直接 `RAISE(ABORT)`；
- 只读视图 `v_legacy_shift_report` 与 `v_dst_old_shift_report` 以原中文列名
  （`工位,原班号,原事件号,件数`）直接暴露两张已发旧报，外部 `sqlite3`/BI
  工具可 `SELECT … FROM v_legacy_shift_report` 重读；
- `audit_log`：只追加审计（同样有禁改删触发器），每行带 `run_id` 与
  `station_code`，可按更正 run 核对“其他工位无新增记录”。

## 出件清单（`output/`）

- `reports/20261208_旧日报_四列冻结.csv`：与 `data/legacy_shift_report.csv` 逐字节一致；
- `reports/20261208_新版日报_更正后.csv`：CR-A 后 A 新口径 + 未改动 B；
- `reports/20261101_旧日报_DST_四列冻结.csv`：DST 已发旧报四列；
- `reports/20261101_C工位_更正中间版.csv`：CR-C 后、补签前；
- `reports/20261101_新版日报_DST_确认后.csv`：CR-C + C3 补签最终结果（含 D）；
- `reports/事件追溯明细_报表到原事件.csv`：全部报表行 → 原事件/UTC/班窗/口径；
- `pending/`：旧报时点待核、当前待核、C3 补签流水；
- `audit_log.csv`：全部审计记录；
- `confirmed_view.json`：独立读取的确认结果视图；
- `verification.json`：49 项校验 + 6 项并发读者检查的完整结果；
- `manifest.json`：全部出件与数据库的字节数/sha256 与场景常量。

## 代码布局

- `shiftreport/timeutil.py`：偏移墙钟 ↔ UTC 纪元；
- `shiftreport/domain.py`：半开区间归属、UTC 排序、单工位重算（纯函数）；
- `shiftreport/schema.py`：DDL 与不可变/只追加触发器；
- `shiftreport/storage.py`：aiosqlite 连接与只读仓储；
- `shiftreport/scenario_data.py`：两幕确定性数据与期望常量；
- `shiftreport/seed.py`：建库、导入旧四列 CSV、冻结两张旧报、登记待核；
- `shiftreport/scenario.py`：CR-A/CR-C/补签时间线与确认视图；
- `shiftreport/artifacts.py`：CSV/JSON/manifest 出件；
- `shiftreport/verify.py`：独立校验电池（49 项）；
- `shiftreport/demo.py` / `cli.py` / `__main__.py` / `run_demo.py`：编排与入口；
- `tests/test_shiftreport_scenario.py`：8 个 unittest 用例。

校验结果：`.venv/bin/python run_demo.py` → `49/49 通过`（另含 6 项并发读者
快照检查），进程退出码 0；
`.venv/bin/python -m unittest discover -s tests` → 8/8 OK；
系统 `python3`（3.14）下同样全部通过；连续两次运行的全部 CSV/JSON 出件
sha256 完全一致（确定性可复算）。
