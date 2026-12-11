# 来票导入与归档读取

这是一套独立于 `cattrs` 的小型归档组件（`ticket_archive`），用于把来票、校订、补证、撤销按**发生**归档，并输出可回查的版本化三列视图。

## 核心规则

- **发生身份是原回条编号（`origin_no`）**，不是“活动名 + 测次号”。设备换代前后的测次 17、复位前后的同一序号、启动批号不同的两次测量，都会各自保留一行。
- **校订/补证必须指向发生**。只写活动名和测次号不会被猜测绑定；`targets` 指向多处时保持 `pending`，不落到任何一处。
- **原始票与发生票不可撤销**，撤销只作用于校订或补证；撤销按事件回放，作用于它之前已生效的版本。
- **发布版本不可变**。每次 `release()` 固定当次生效值和待核清单，之后导入/撤销不会改写旧版本。
- **重复来票去重**：同一表单号、同样内容视为迟到重送，不重复计数，也不会复活已撤销的表单；同一原回条编号换内容导入会直接报错。
- **同显示值仍是不同票**：两行测量值都为 3，只要原票号不同，就各占一行。

## 用法

```python
from ticket_archive import Archive, TicketForm

archive = Archive()
archive.import_many([
    TicketForm(form_no="T-1", kind="来票", origin_no="A-1",
               activity="活动甲", run_no=17, device="旧设备", value=4),
    TicketForm(form_no="T-2", kind="来票", origin_no="B-1",
               activity="活动甲", run_no=17, device="新设备", value=6),
    TicketForm(form_no="T-3", kind="来票", origin_no="C-1",
               activity="活动甲", run_no=17, device="独立设备", value=3),
])
archive.import_form(TicketForm(form_no="K-1", kind="校订", origin_no="A-1", value=5))

release = archive.release("首版")
print(release.to_csv())          # 原票号,测次号,测量值
print(release.total)             # 14
old = archive.occurrence("A-1")
print(old.baseline_value, old.current_value)  # 4 5
```

校订歧义与撤销：

```python
archive.import_form(TicketForm(form_no="K-5", kind="校订",
                               targets=("A-1", "B-1"), value=5))
# -> pending: 同时引用 2 次发生，只允许改一处
archive.import_form(TicketForm(form_no="F-1", kind="补证",
                               origin_no="A-1", value=5))
# -> applied，合计 14，K-5 仍待核
archive.import_form(TicketForm(form_no="X-1", kind="撤销", cancels="F-1"))
# -> 合计回到 13，F-1 状态 cancelled
```

字段可写英文或中文：`kind/类型` 支持 `来票`、`校订`、`补证`、`撤销`；`原票号`、`测次号`、`测量值`、`启动批号`、`设备` 均可直接作为列名。

## CLI

```bash
# 导入 JSON 或 CSV（可带 --release 立即发布）
python -m ticket_archive.cli --store events.jsonl import forms.json --release --label 首版

# 打开任一历史版本，固定三列
python -m ticket_archive.cli --store events.jsonl show --version 1 --lang zh --csv

# 按发生检索，返回全部匹配，不会合并同活动同测次
python -m ticket_archive.cli --store events.jsonl find --activity 活动甲 --run-no 17

# 单张表单的当前状态与待核原因
python -m ticket_archive.cli --store events.jsonl form K-5
```

`--store` 是追加式 JSONL 事件日志，来票与发布事件都按顺序回放，因此跨进程仍能打开旧版本。

## 两批场景的运行结果

`python -m ticket_archive.demo` 会打印：

- 第一批：按活动名+测次号 17 匹配到 `A-1`、`B-1`、`C-1` 三笔，而非只剩最后一笔；旧设备 `A-1` 保留原始 4 与校订后 5，新设备 `B-1` 保持 6，独立设备 `C-1` 保持 3；生效合计 `5, 6, 3`。
- 第二批：K-5 同时引用两次发生，保持待核；F-1 生效时版本 2 合计 14；F-1 撤销后版本 3 恢复 `4, 6, 3` 合计 13；迟到重送后的版本 4 仍为 13，版本 2 的 14 与当时采用的 F-1 继续可查。

## 测试

```bash
.venv/bin/python -m pytest -q -o addopts= tests/test_ticket_archive.py
```
