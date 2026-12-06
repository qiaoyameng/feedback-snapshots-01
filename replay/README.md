# GSB1109-PERSONAL-62813 离线重放：A 区分拆、B 区换址、迟到末页归属

本题工作区是 Parsel 仓库基线，题面以叙事给出了供方改版事实，但没有附带数据文件。
本目录把题述事实固化为一套**确定性、纯离线**的两版索引/页面夹具与本地账册，
并用真实的 `parsel.Selector` 读取索引、驱动任务派发与对账，最后让 A2 末页响应迟到到达，
产出任务清单、缺口清单和新旧两版账的归属核对。

## 结论速览

- **真正重新发出的任务只有 1 条**：`T-v2-A2-p3` —— 新版 A2 的末页（第 3/3 页），
  URL `https://catalog.gsb62813.test/v2/A2/page-3.html`，范围 `A-0101..A-0120`（20 条）。
- **迟到前仍缺的范围**：物理仓库唯一缺口是 `A-0101..A-0120`；旧版 v1 账的 `A#p2`
  声明范围 `A-0061..A-0120` 中，前 40 条 `A-0061..A-0100` 已随 A2 第 1、2 页入库。
- **迟到末页归属合理**：该批次在新账直接归属 `v2/A2#p3`（A2 三页齐备）；
  在旧账经声明拆分映射 `v1/A = A1(A-0001..A-0060) ⊔ A2(A-0061..A-0120)` 与稳定记录号、
  sha256 指纹归属 `v1/A#p2` 尾段。物理记录只入库一次，两版账各一条归属绑定，重复处理幂等。
- **两个陷阱均有反例对照**：按链接位置复用会漏掉 A2 末页、误发 B 两页（2 条错误任务）；
  按 URL 身份会误发 A1 两页 + B 两页（共 5 条）。正确的“声明范围 × 本地实际交付 +
  旧目录对账”策略只发 1 条。

## 题面事实到夹具的映射

| 题面事实 | 夹具中的固化方式 |
| --- | --- |
| 地区索引由 Parsel 读出 | `region_replay/parsing.py` 用 `parsel.Selector` 解析 `ul#region-list > li.region` 的 `data-range-*`、`data-pages`、`data-page-size` 与 `a.region-link[href]` |
| 旧 A 拆成 A1、A2 | v1 索引 `A` 声明 `A-0001..A-0120`（2 页×60）；v2 索引同列表第 0 位是 `A1`（`A-0001..A-0060`，2 页×30，链接位置与旧 A 相同），第 1 位是 `A2`（`A-0061..A-0120`，3 页×20） |
| A1 的旧记录已入库 | 账册回执 `rcpt-v1-A-p1`（旧 A 第 1 页）持有 `A-0001..A-0060`，与 A1 声明范围逐 ID 重合 |
| A2 停在第二页 | 账册有 `rcpt-v2-A2-p1`（`A-0061..A-0080`）、`rcpt-v2-A2-p2`（`A-0081..A-0100`）；第 3 页末页 `A-0101..A-0120` 无回执 |
| B 只是换了地址 | v1 B 在旧主机 `catalog-old.gsb62813.test/regions/B/pages/`，v2 B 在 `catalog.gsb62813.test/v2/B/`；分区码、范围 `B-0001..B-0048`、48 条记录及逐条 sha256 完全相同 |
| 旧版记录仍按旧目录对账 | 冻结保留 v1 全部页面（含从未取回的 `v1/A/page-2.html`）；对账以声明范围 + 稳定记录号 + 指纹跨版映射，不依赖旧 URL 重新抓取 |
| 末页响应迟到 | `LateResponseQueue` 把 `v2/A2/page-3.html` 的响应挂起，先出规划快照与缺口清单，再 `flush()` 迟到送达 |

## 运行

在仓库根目录（使用仓库自带 `.venv`，已安装 parsel 1.12.1）：

```sh
# 1) （可选）重新生成确定性夹具；仓库已包含生成结果
.venv/bin/python replay/build_fixtures.py

# 2) 执行离线重放，产物写入 replay/output/
.venv/bin/python replay/run_replay.py

# 3) 运行验收测试（10 项）
.venv/bin/python -m pytest replay/tests -q -o addopts=
```

重放不发起任何网络请求：所有 `https://*.gsb62813.test/...` URL 由
`region_replay/transport.py` 映射到 `replay/fixtures/site/<host>/<path>` 下的冻结文件。
重复运行结果逐字节一致（固定重放时钟与内容）。

## 目录

- `build_fixtures.py` — 确定性生成两版索引、全部分页 HTML 与初始账册 `state/ledger.json`。
- `fixtures/site/` — 冻结的 v1/v2 供应商站点树（URL 路径即目录路径）。
- `fixtures/state/ledger.json` — 重放起点的本地仓库与回执（不含迟到批次）。
- `region_replay/model.py` — 记录号区间、sha256、账册/任务/判定数据模型。
- `region_replay/parsing.py` — Parsel 索引与分页解析、哈希自校验。
- `region_replay/planning.py` — 声明范围 lineage 推导、正确承接规划、旧账视图、两种朴素对照规划。
- `region_replay/transport.py` — 离线传输与脚本化迟到响应队列。
- `region_replay/replay.py` — 分阶段编排、不变量核对、JSON/JSONL/报告写出与 CLI。
- `region_replay/report.py` — 中文 Markdown 报告渲染。
- `tests/test_replay.py` — 10 项验收测试（结论、陷阱对照、幂等、确定性、CLI、夹具一致性）。
- `output/replay-report.md` — 本次重放的完整审计报告（由脚本生成）。
- `output/replay-result.json` — 全量结构化结果（判定、任务、归属、不变量、事件）。
- `output/replay-events.jsonl` — 分阶段事件序列。
- `output/ledger-after-late.json` — 迟到入库并双账归属后的账册快照。

## 判定规则要点

1. 版本关系只从两版索引**声明的分区范围**推导：旧 A 范围被 A1、A2 互不相交地精确覆盖才认定拆分；
   B 范围与分区码不变、仅 URL 变化且记录指纹一致才认定换址。
2. 任务是否发出按“新索引声明的每一页期望 ID 区间 × 本地仓库实际持有（含跨版旧回执）”判定，
   不按链接 DOM 位置或 URL 字符串。
3. 旧账对账使用同一套稳定记录号与内容指纹做跨版范围映射；同一物理记录全局去重，
   多版账册只写归属绑定，不重复入库。
