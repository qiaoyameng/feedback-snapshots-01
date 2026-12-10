# 离线分册采集诊断

这是一套可离线复跑的核对器，用来把三册采集中容易混在一起的状态分开：
**页面解析警告**、**HTTP 200 占位正文**、**合法空零件**、**响应覆盖错册**。

## 判据

| 观察 | 判定 | 是否故障 |
| --- | --- | --- |
| A 首页表格内的 `<a href="/b/2">` 触发 `table-voodoo`，但同页仍有 `data-book="A"` 的 `/a/2` | `warning_with_link` | 否 |
| `/b/2` 返回 HTTP 200，正文仅 `<title>制单中</title>` | `pending_fetch` | 是，可重取 |
| `/b/2` 返回 `section[data-book="B"][data-page="2"][data-total="0"]` | 合法空零件，`confirmed` | 否 |
| `/c/2` 返回只声明 `data-book="B"` 的零件 | `pending_verification` | 是，须来源侧补正 |
| 某链接同时被 B 的候选引用 | 单份响应只按它实际声明的分册判定 | — |

关键规则：

- HTTP 200 不等于成功；`制单中` 不是零件。
- `data-total="0"` 是合法空零件，不是占位。
- 覆盖范围由响应实际声明的 `data-book` 决定，不由请求 URL 决定。
- 未登记的链接不参与发现；但它若被别的分册候选引用，仍只按单份响应声明判定。
- A 已发布的签名目录、实际请求次数在恢复时保持不变。

## 复跑

```sh
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m fascicle_collect.cli --state artifacts/state.json --artifacts artifacts initial
.venv/bin/python -m fascicle_collect.cli --state artifacts/state.json --artifacts artifacts resume
```

## 产物

- `artifacts/initial-check.json`：初次采集的页面、检查单与回执证据。
- `artifacts/recovery-sheet.json`：初次后的恢复请求单。
- `artifacts/resume-check.json`：恢复后的状态与不变量，含 A 发布物逐字段未变。
- `artifacts/recovery-sheet-after.json`：恢复后剩余的 C 待核请求。
- `artifacts/state.json`：可重开的持久化状态（含每 URL 游标与全部回执）。
