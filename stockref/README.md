# stockref — 仓库卡片 `data-stock-ref` 库存引用核对

面向 GSB1109-PERSONAL-63048 题面场景的独立 Python 包。用本仓库自带的
html5lib 解析“仓库整页”与“独立增量片段”HTML，抽取卡片与正式说明，沿
`data-stock-ref` 链做跨说明解析，并给出带来源标记、确认门禁、待核链路与
增量重核范围的 JSON 出件。

仅依赖 Python 3.12 标准库 + 工作区中的 `html5lib`（及其 `six`/`webencodings`）。

## 题面规则与实现对应

- 每张卡保留 `data-stock-ref`；一条说明也可以用 `data-stock-ref` 继续引用另一条说明。
  解析器沿“卡 → 说明标识 → 说明标识 …”走链，见 `stockref/resolver.py`。
- 身份按**仓（repo）命名空间**隔离：甲的 `s4` 与乙的 `s4` 是两条独立链、两份不同库存；
  同一标识在两仓可各有同名卡，绝不会跨仓合并。
- 甲表格内的正式 `s4` 写在 `<table>` 标记中，html5lib 构树时按表格错位（foster
  parenting）把节点移到 `table` 外；提取器同时记录 `authored_in_table=true` 与
  构树后的 `dom_in_table=false`，但仓/来源归属取自该来源件（甲的整页 `jia-page`），
  即“移到表外但仍属甲”。
- 甲的独立增量片段中同一标识曾有两份 `official` 正式候选：该时刻相关卡返回
  `pending_review` / `duplicate_official`，并在 `pending.visible_chain` 与
  `pending.candidates` 中给出当时可见链路和全部候选（含各自来源片段）。
- 其中一份候选暂时撤回后，只剩唯一有效候选，引用恢复，两张预备卡转为
  `confirmed` 并带该候选的库存。
- 出件每张卡都带 `source`（`kind=page|fragment`、`id`、`label`）与
  `origin_label`：整页来源为 `"整页"`，片段来源为 `"片段·<片段名>"`。
- **只有 `confirmed` 的卡才输出 `stock`**；待核卡 `stock=null`、`stock_source=null`。
  没有引用的旧卡不进引用链，直接以卡面文字确认（`resolution="card_face"`），
  卡面库存照常上报。
- 链上出现循环时返回 `pending_review` / `cycle`，附 `cycle_path`（如
  `["cyc-a","cyc-b","cyc-a"]`）与完整 `visible_chain`。
- 变化后的增量核对用反向依赖闭包只找能到达被改标识的卡：本题撤回
  `dup-ref-a` 时受影响集合恰好是两张甲预备卡 `prep-a`、`prep-b`；乙整仓、
  甲片段、甲整页的其他卡均以原结果继续可查，见 `stockref/incremental.py`。

## 输入契约

### Bundle 清单（推荐）

一个目录含 `bundle.json`（见 `../scenario/bundle.json`）：

```json
{
  "repos": {"jia": {"label": "甲"}, "yi": {"label": "乙"}},
  "sources": [
    {"id": "jia-page", "repo": "jia", "kind": "page",
     "label": "甲·仓库整页", "path": "sources/jia-page.html"},
    {"id": "jia-frag", "repo": "jia", "kind": "fragment",
     "label": "甲·独立增量片段", "path": "sources/jia-frag.html"},
    {"id": "yi-page", "repo": "yi", "kind": "page", "path": "sources/yi-page.html"}
  ],
  "events": [
    {"seq": 1, "type": "withdraw_candidate", "repo": "jia",
     "note_id": "dup-ref", "candidate_id": "dup-ref-a"}
  ],
  "states": {"t0": {"events": []}, "t1": {"events": [1]}}
}
```

- `kind="page"` 用 `html5lib.parse`（整页文档）；`kind="fragment"` 用
  `html5lib.parseFragment`（增量片段）。
- 来源也可用内联 `"html": "<!DOCTYPE..."`，无需文件。
- `events` 支持 `withdraw_candidate`/`withdraw`、`restore_candidate`/`restore`、
  `set_status`；事件按 `seq` 回放。`as_of` 可取 `null/current`（全部事件）、
  `initial`（无事件）、`states` 中的状态名或序号。
- 也可在清单里直接给结构化 `cards` / `notes` 记录（字段同输出），与 HTML 抽取合并。

### HTML 标记约定

- 卡：元素带 `data-card-id`（或 `data-card`、`id`、class 含 `card`）；
  引用属性 `data-stock-ref="<说明标识>"` 直接放在卡元素上（也兼容放在卡内后代）。
  卡面文字取元素文本；卡面库存取 `data-stock`/`data-qty`、class 含 `stock|qty`
  的子元素数字，或“库存 N”文本。
- 说明：元素带 `data-note-id`（或 `data-note`、`id`、class 含 `stock-note`）；
  同一 `data-note-id` 的多个元素即多份候选。`data-candidate-id` 是候选唯一键
  （缺省按 `来源::标识#序号` 生成）。
- 正式/撤回状态：`data-status="official|withdrawn|draft"`，或 class
  `formal/official` 与 `withdrawn/retracted`，或 `data-formal="true"`；
  未显式标记的说明元素按正式候选处理。
- 说明的续引同样写 `data-stock-ref`；库存口径同卡面。
- 元素级 `data-repo` / `data-owner-repo` 可覆盖来源件的仓归属（默认以来源件
  声明的 `repo` 为准）。

## 输出契约

`build_report` / `python -m stockref report` 返回：

```json
{
  "schema": "stock-ref-report/v1",
  "as_of": "t1-withdrawn",
  "repos": [{"repo": "jia", "label": "甲", "card_count": 5,
             "confirmed": 4, "pending_review": 1, "cards": [ ... ]}],
  "cards": [
    {
      "card_id": "prep-a", "repo": "jia", "repo_label": "甲",
      "name": "发布预备卡 A", "card_text": "...", "data_stock_ref": "dup-ref",
      "source": {"kind": "page", "id": "jia-page", "label": "...", "origin_label": "整页"},
      "origin_label": "整页",
      "status": "confirmed", "resolution": "reference_chain", "confirmed": true,
      "stock": 26,
      "stock_source": {"type": "note", "note_id": "dup-ref",
                       "candidate_id": "dup-ref-b", "source_id": "jia-frag-release"},
      "resolved_text": "...",
      "chain": [ {"step": 1, "kind": "card", "id": "prep-a", "ref": "dup-ref", ...},
                {"step": 2, "kind": "note_ref", "note_id": "dup-ref",
                 "selected_candidate": {"candidate_id": "dup-ref-b", ...}, "ref": null} ],
      "pending": null,
      "location": {"dom_path": "...", "dom_in_table": false,
                   "authored_in_table": true, "region": "table-foster-outside"}
    }
  ],
  "pending_cards": [ ... ],
  "summary": {"total_cards": 8, "confirmed": 7, "pending_review": 1,
              "with_stock": 7, "pending_reasons": {"cycle": 1}}
}
```

待核卡的 `pending` 形如：

```json
{"code": "duplicate_official",
 "reason": "同一标识当前可见两份及以上正式说明……",
 "visible_chain": [ ... ],
 "candidates": [ {"candidate_id": "dup-ref-a", "status": "official",
                  "source_id": "jia-frag-release", ...}, ... ],
 "candidate_count": 2}
```

原因码：`cycle`（循环）、`duplicate_official`（两份及以上正式候选）、
`reference_withdrawn`（引用说明已撤回且无唯一替代）、`reference_not_found`
（本仓无该标识）。

增量 `recheck_after` 返回 `schema="stock-ref-recheck/v1"`，含 `scope`
（受影响卡键、传播 trace、`recomputed_only_affected=true`）、
`rechecked_cards`、`unchanged_cards`、按 `(repo, source_id)` 分组的 `regions`、
`preserved_queryable`（未受影响的仓与区域）、`baseline_report` 与合并后的
`current_report`。

## 命令行

在仓库根目录（工作区）执行：

```sh
# 当前状态（应用 bundle 内全部事件）的完整出件
.venv/bin/python -m stockref report scenario/bundle.json -o scenario/out/report-current.json

# 某一时间截面（t0：两份正式候选并存）
.venv/bin/python -m stockref report scenario/bundle.json --as-of t0-duplicate

# 应用撤回事件，只重核受影响的两张甲卡
.venv/bin/python -m stockref recheck scenario/bundle.json \
  --event scenario/events/withdraw-dup-ref-a.json --baseline-as-of t0-duplicate

# 直接解析单个 HTML 页面（默认仓 jia；片段/他仓用 scan-html 或清单）
.venv/bin/python -m stockref report scenario/sources/yi-page.html --compact
.venv/bin/python -m stockref scan-html --repo yi --kind page scenario/sources/yi-page.html
```

也可用根目录门面：`python stock_ref.py report scenario/bundle.json`。

## 库 API

```python
from stockref import load_bundle, build_report, recheck_after, load_event, extract_html

bundle = load_bundle("scenario/bundle.json")
t0 = build_report(bundle, as_of="t0-duplicate")
t1 = build_report(bundle, as_of="t1-withdrawn")

result = recheck_after(bundle, load_event("scenario/events/withdraw-dup-ref-a.json"),
                       baseline_as_of="t0-duplicate")
assert result["scope"]["affected_card_ids"] == ["prep-a", "prep-b"]

inline = build_report({
    "repos": {"jia": {"label": "甲"}},
    "sources": [{"id": "p", "repo": "jia", "kind": "page",
                 "html": '<section class="card" data-card-id="c1" '
                         'data-stock-ref="n1"></section>'
                         '<div class="stock-note" data-note-id="n1" '
                         'data-stock="9">说明</div>'}],
})
```

`import stock_ref`（根目录 `stock_ref.py`）暴露同一套 API 与 `main`。

## 测试

```sh
# 钉选 .venv（Python 3.12，无 pytest 也可）
.venv/bin/python -m unittest discover -s tests -p 'test_*.py' -v

# 系统 pytest（需禁用会绑定端口的 rerunfailures 插件）
python3 -m pytest tests/test_stockref.py -q -p no:rerunfailures
```

`tests/test_stockref.py` 共 17 个用例，逐条锁定题面：来源标记、foster 归属、
甲乙同名 `s4` 隔离、旧卡卡面、循环链路、t0 双候选待核、撤回后恢复、库存门禁、
增量影响集合恰好两张卡、区域保持可查、JSON 可序列化、内联契约与 CLI 子进程。

## 目录

- `stockref/extractor.py` — html5lib 解析、卡/说明抽取、表格原始跨度与 foster 位置判定。
- `stockref/bundle.py` — 清单加载、记录规范化、事件回放与状态截面。
- `stockref/resolver.py` — 链遍历、循环/双候选判定、确认门禁与报告装配。
- `stockref/incremental.py` — 仓内反向依赖闭包与仅受影响卡重核。
- `stockref/cli.py` / `stockref/__main__.py` — 命令行。
- `stock_ref.py` — 根级 CLI/API 门面。
- `scenario/` — 题面全场景夹具、事件与示例出件。
- `tests/test_stockref.py` — 验收测试。
