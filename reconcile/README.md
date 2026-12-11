# reconcile —— SQLite 对账库的可导出、可重开来路

两台 SQLite 对账库都提供名为 `daily` 的查询入口，并且可能给出完全相同的合计
（例如正式库两笔已确认合计 10，对照库一笔确认加一笔估计也是 10）。只留下 SQL
文本时，无法判断对外的数字来自哪一组记录。本包在不依赖第三方库的前提下，让每个
出件版本都能追溯到**真实库名、底账原行（含 SQLite `rowid`）和采用的版次**。

## 数据模型

每个对账库是一个独立的 SQLite 文件，包含：

- `ledger_entries`：底账表（`entry_id`、`booked_at`、`status`、`amount`）。
- `daily`：唯一的查询入口视图，显式带出基表 `rowid`，定义 SQL 固定且随出件保存。
- `ledger_metadata`：记录该库的真实库名（`database_name`）与格式版本。
- `report_issues` / `report_issue_sources`：出件台账。每次出件把当时的
  `daily` 结果整体冻结，包括合计、行数、来源 SQL、版次和来源行指纹。

出件是不可变快照：出件之后再补记账务，旧版报告的合计与原行不变，只有下一版才会
反映新数字。

## 本地入口

统一通过 `python -m reconcile <子命令>` 使用，输出均为 JSON：

| 子命令 | 作用 |
| --- | --- |
| `build --db DB --name NAME` | 新建对账库并登记真实库名 |
| `book --db DB --entry E --at T --status confirmed\|estimated --amount N` | 记一笔底账 |
| `daily --db DB [--schema S]` | 查询 `daily`（可查附加库的 `S.daily`） |
| `publish --db DB --issue I --at T [--version V] [--export FILE]` | 冻结一个出件版本，可同时导出 JSON |
| `export --db DB --issue I [--version V] --out FILE` | 单独导出现有出件 |
| `reopen --file FILE [--db DB]` | 不接触数据库，直接重读出件 JSON |
| `verify --file FILE [--db DB]` | 把出件与真实数据库严格核验 |
| `explain --db DB --issue I [--version V]` | 查看库内存储的完整来路 |
| `attach --main A --peer B [--schema S]` | 附加第二个库并解析同名 `daily` 的生效来源 |

## 核验规则

`verify` 全部通过才返回退出码 0，任何一项不符都抛出 `ProvenanceMismatchError`
（CLI 退出码 2）：

1. 出件中的真实库名必须与目标库 `ledger_metadata` 一致；
2. 同一出件代码与版次必须存在，且合计、行数、来源 SQL、指纹逐项一致；
3. 出件保存的每个 `rowid` 必须仍能在底账中解析到完全相同的原行；
4. 库内 `daily` 视图定义必须与出件保存的来源 SQL 一致；
5. 用底账原行重算的指纹必须与存储指纹一致。

因此，即使对照库把合计改成相同的 12，它也无法成为正式库旧报告的来源：库名、
指纹或原行至少有一项对不上。

## ATTACH 同名对象

`ATTACH DATABASE` 之后，若本地库（`main`）与附加库都定义了 `daily`，SQLite 对
未限定的 `daily` 总是优先解析到 `main`。`attach_database` /
`effective_daily_database` / `explain_daily` 会列出所有候选对象及其文件、类型、
视图 SQL，并指出真正生效的 schema；要查附加库必须显式写 `peer.daily`。

## 典型流程

```sh
# 两台库各显示 10
python -m reconcile build --db official.db --name official-ledger
python -m reconcile book --db official.db --entry OFF-001 --at 2026-12-12T09:00 --status confirmed --amount 4
python -m reconcile book --db official.db --entry OFF-002 --at 2026-12-12T10:00 --status confirmed --amount 6
python -m reconcile build --db comparison.db --name comparison-ledger
python -m reconcile book --db comparison.db --entry CMP-001 --at 2026-12-12T09:30 --status confirmed --amount 7
python -m reconcile book --db comparison.db --entry CMP-002 --at 2026-12-12T10:30 --status estimated --amount 3

# 正式库出旧一页（10，两笔）并导出
python -m reconcile publish --db official.db --issue R-2026-12-12 --at 2026-12-12T11:00 --export official-v1.json

# 补交一笔 2：旧报告仍是 10，下一版才是 12
python -m reconcile book --db official.db --entry OFF-003 --at 2026-12-12T11:30 --status confirmed --amount 2
python -m reconcile publish --db official.db --issue R-2026-12-12 --at 2026-12-12T12:00
python -m reconcile reopen --file official-v1.json      # total 仍是 10，原行仍是 OFF-001/OFF-002

# 对照库改成相同的 12，仍不能冒充旧报告来源（退出码 2）
python -m reconcile verify --file official-v1.json --db comparison.db
# 回到正式库核验通过（退出码 0）
python -m reconcile verify --file official-v1.json --db official.db
```

## 测试

跨库来源回归位于 `tests/test_reconcile.py`，只依赖标准库 `sqlite3` 与 pytest：

```sh
.venv/bin/python -m pytest tests/test_reconcile.py -v
```
