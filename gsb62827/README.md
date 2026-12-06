# GSB-62827 — 三个 Feedparser 订阅「0 条」事件的可复现调度演练

本目录是针对任务 `GSB1109-PERSONAL-62827` 的完整可执行解答：用**本地
`responses` 响应 + 受控时钟**，沿 feedparser 的真实请求与解析调用路径，
复现值班时三个订阅的三种不同处境，并验证修正后的调度语义。

- 被解析的是仓库内未修改的 `feedparser.parse`（真实路径：
  `parse` → `api._open_resource` → `http.get` → `requests.get` →
  SAX 严格解析 / SGML 宽松解析）；`responses` 只替换 HTTP 传输层。
- 时钟是 `FakeClock`，所有时间点、预算、调用与下次时间都确定性可复现。
- 状态以 JSON 原子落盘，调度器可从文件恢复，模拟会话重启后按各自实际进度继续。

## 三个订阅与判定

| 订阅 | 站点 | 08:00 真实调用 | 配额 | 完整表示 | 能否确认空 | 修正后处置 |
| --- | --- | --- | --- | --- | --- | --- |
| `alpha-empty` | `empty.test` | 1 次，HTTP 200 合法空 Atom（`atom10`, `bozo=False`, 0 entries） | -1（6→5） | 是 | **能**：合法空 feed | 记 `confirmed_empty`，按 30 分钟节拍排下次 08:30，**不重试** |
| `beta-broken` | `broken.test` | 1 次；响应头（含完整 `Content-Length`）后正文被截断，`ChunkedEncodingError: IncompleteRead`，`bozo=True` | -1（请求已发出、字节已流动） | 否 | **不能**：0 条只是因为没有完整 entry | 站点冷却 15 分钟，08:15 重试读到完整 feed（2 条）成功 |
| `gamma-pending` | `pending.test` | 0 次（08:00 节拍只有 2 个席位，被 Alpha/Beta 取得） | 0（6→6） | 无 | 未知 | 保持 due；重启后 08:05 取得首个席位，完整 feed（1 条）成功 |

关键判据在 `gsb62827/classify.py`：**`len(entries) == 0` 本身不证明空**。
截断文档同样可能得到 0 个完整 entry 且 `bozo=True`；只有「非 bozo +
被接受的完整表示 + 0 entry」才判定 `confirmed_empty`。

## 时间线（受控时钟，UTC 锚定 2026-12-07 08:00:00）

| 时刻 | 会话/节拍 | 实际任务调用 | 预算流水（站点余额） | 结果与下次时间 |
| --- | --- | --- | --- | --- |
| 08:00 | 会话 1 初始节拍（2 席位） | Alpha #1、Beta #1；Gamma 跳过 `no_seat` | empty 5、broken 5、pending 6 | Alpha 空确认 → 下次 08:30；Beta 中断 → 冷却/重试 08:15；Gamma 仍 due |
| 08:05 | **会话重启**，从 `state.json` 恢复后首个节拍 | Gamma #1 | pending 5 | Gamma 首次席位成功（1 条）→ 下次 08:35；此时 Beta 仍在冷却 |
| 08:10 | 冷却探针节拍 | 无 | 无变动 | 无到期项 |
| 08:15 | Beta 冷却结束 | Beta #2 | broken 4 | 完整 feed 成功（2 条），冷却清除 → 下次 08:45 |
| 08:30 | Alpha 例行节拍（非重试） | Alpha #2 | empty 4 | 再次确认空 → 下次 09:00 |
| 08:35 | Gamma 例行节拍 | Gamma #2 | pending 4 | 成功 → 下次 09:05 |
| 08:45 | Beta 例行节拍 | Beta #3 | broken 3 | 成功 → 下次 09:15 |

对账：**7 次调度调用 = 7 条预算流水 = `responses` 记录的 7 次真实 HTTP
调用**（per-URL：Alpha 2、Beta 3、Gamma 2）。

报告与状态产物：

- `gsb62827/evidence/report.md` — 完整证据报告（每个节拍、预算台账、
  任务调用表、`responses` 线级证据、最终下次时间、17 项检查）。
- `gsb62827/evidence/transcript.txt` — 演示脚本的实际标准输出存档。
- `gsb62827/evidence/state.json` — 最后一次节拍后的持久化会话状态
  （specs / 各订阅进度 / 站点预算与冷却 / 全部审计记录）。

## 运行方式

在仓库根目录、使用 `.venv`（已按 `.feedback/requirements.txt` 安装
`responses`、`pytest` 与可编辑的 feedparser）：

```sh
# 跑完整场景并重新生成 evidence/report.md 与 evidence/state.json
.venv/bin/python -m gsb62827.demo

# 只跑不变量测试（10 个用例）
.venv/bin/python -m pytest -q tests/test_gsb62827_dispatch.py

# 文档要求的基线冒烟测试
.venv/bin/python -m pytest -q -o addopts= tests/test_make_safe_absolute_uri.py
```

`demo` 退出码非 0 表示任一核对检查失败；当前为 `All 17 scenario checks
passed`。整个仓库测试套件也保持全绿（`4307 passed, 8 skipped`，含新增
10 个用例）。

## 代码地图

- `clock.py` — `Clock` 协议、`FakeClock` 受控时钟与时间格式化。
- `model.py` — 订阅规格、结果分类常量、预算/调用/跳过记录、持久化状态。
- `classify.py` — 从真实 `FeedParserDict` 判定
  `confirmed_empty / feed_ok / interrupted / transport_failure / http_error`，
  并给出 `complete_representation` 与 `empty_confirmed`。
- `fetcher.py` — `FeedparserFetcher`，直接调用真实 `feedparser.parse`，
  单 feed 异常不会杀死整个节拍。
- `scheduler.py` — `Scheduler`：到期排序、每节拍席位（默认 2）、
  站点冷却门、站点预算门、派发记账、JSON 原子持久化与 `restore`。
- `scenario.py` — 三个本地 feed 载荷与 `LocalFeedScript`
  （Beta 首次返回长度不匹配的截断响应，其后返回完整 feed）。
- `legacy.py` — 事故旧策略（「0 条即重试」+ 重试重锚节拍）的对照仿真，
  可执行地复现 Alpha 被多发一次并错过 08:30 固定检查。
- `demo.py` — 端到端时间线、17 项核对、Markdown 报告生成与 CLI。
- `tests/test_gsb62827_dispatch.py` — 不变量测试：分类、初始三态、
  重启续跑与恢复、空订阅节拍精确性、冷却站点隔离、席位饥饿、预算门、
  旧策略对照、demo 端到端。

## 设计要点（对应事故根因）

1. **以解析结果而非 entry 计数决策**：`bozo`/完整表示决定「空是否可确认」，
   避免把 Beta 的截断 0 条误判为空。
2. **配额只在真实派发时扣减**：未取得席位的 Gamma 没有调用、没有流水；
   Beta 的中断调用仍扣配额（请求已上线、已有字节流动），并用
   `responses.calls` 独立对账。
3. **确认空走正常节拍，绝不立即重试**：Alpha 的 `next_due` 只由成功观测
   （含空确认）+ interval 决定，因此 08:30 的例行检查不会被重试扰动。
4. **冷却与预算是 per-site**：一个站点冷却不阻塞其他站点的到期项；
   席位是每节拍容量，节拍结束即释放，饥饿项下一节拍可获得席位。
5. **重启按持久化进度续跑**：`attempts`、`next_due`、`cooldown_until`、
   预算余额与审计日志全部落盘，恢复后无需重新判定已完成的历史。
