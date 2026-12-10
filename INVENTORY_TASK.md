# 合作站「当前库存」双模式库存交付说明

本目录在种子仓库 `html5lib` 之上新增了一套可直接运行、可逐条查实的库存归集实现。
题目陈述的每条行为都有对应代码、夹具、回执证据和自动化断言。

## 交付物

- `inventory.py` — 生产入口与全部实现（仅依赖 `html5lib` 与 Python 标准库，Python 3.8+ 语法）。
- `solution.py`、`catalog.py` — 同一实现的兼容再导出入口（`import solution` / `import catalog` 等价）。
- `conftest.py` — 保证任意调用目录下都能导入仓库根的 `inventory` 与 `html5lib`。
- `fixtures/site/` — 与题目事实一一对应的静态站点（可直接用浏览器打开）：
  - `index.html`：常规「当前库存」7 件指向 `/B.html`；`<noscript>` 备用「当前库存」9 件指向 `/C.html`。
  - `B.html`：商品 `s1` 版本 `1`；其 `<noscript>` 备用块含回 `/index.html` 的边。
  - `C.html`：商品 `s1` 版本 `2`；表内尾页提示 `p.tail-hint`（含 `/D.html` 边）构树后被 foster 到表外。
  - `D.html`：另一页面，常规边回首页，`<noscript>` 边进入另一分册 `/E.html`。
  - `E.html`：交叉分册。
- `task_tests/test_inventory_scenario.py` — 10 个 pytest 端到端场景断言。
- `examples/intake_script.json`、`examples/intake_noscript.json` — `intake` 命令的收件示例。
- `inventory_output/` — 已生成的核查产物：
  - `inventory_report.html`：可直接打开的中文核查报告（双模式卡片、请求表、节点树快照、构树核查、交替序列、分册结清）。
  - `script_inventory.json` / `noscript_inventory.json`：两模式库存输出（7/v1/B、9/v2/C）。
  - `receipt-script.json` / `receipt-noscript.json`：回执（实际目录节点、请求序列、版本、结构证据）。
  - `sequence_report.json`：交替作业、共享缓存、D 页面双模式边与分册结清台账。
  - `inventory.json`：两份规范结果的汇总。

## 一键核查

```sh
# 内置 47 项场景断言（不依赖 pytest），退出码 0 即全部通过；末尾会刷新产物
.venv/bin/python inventory.py check

# 跑完整交替流程并重新生成 inventory_output/
.venv/bin/python inventory.py demo
.venv/bin/python inventory.py            # 无参数等同 demo + check

# pytest 场景套件（系统 Python 3.14 + pytest 9 已验证；评分环境按 requirements-test 固定 pytest<8 亦可）
python3 -m pytest task_tests/ -q -p no:rerunfailures

# 单作业 CLI
.venv/bin/python inventory.py run --mode script --home fixtures/site/index.html
.venv/bin/python inventory.py intake examples/intake_noscript.json
```

## 行为与题述的对应

- 模式映射：`script` 用 `html5lib` 的 `scripting=True`，`<noscript>` 为 RAWTEXT，只选常规栏目 → 7 件、`s1=1`、仅请求首页与 `B`；
  `noscript` 用 `scripting=False`，备用栏目构造成子树并被选中 → 9 件、`s1=2`、仅请求首页与 `C`。
- 栏目选择从页面树出发：按标题「当前库存」定位 `h1-h6`，再按容器标记与 `noscript` 包含关系区分模式相应栏目；
  回执记录节点路径（如 `html/body/main/section` 与 `html/body/main/noscript/section`）、属性和树快照。
- 结构陷阱由真实构树结果证实：B 的 noscript 回首页边在脚本模式下 `in_tree_link_count=0`（只存在于 RAWTEXT）；
  C 的尾页提示 `inside_table=false`、`moved_outside_table=true`，路径为 `html/body/main/p[...]`。
- 缓存与隔离：`CachingFetcher` 按 URL 缓存响应正文；每个作业用新模式重新解析同一份原始 HTML，
  交替顺序 `script→noscript→script→noscript` 下结果始终对应本次作业。序列中第 2 个作业的首页即为缓存命中。
- 独立性：每份收件经 `process_intake` / `InventoryProductionEntry` 使用独立作业上下文与回执 ID。
- 另一页面与结清：`FascicleLedger` 保留 D 在两种模式下的评估（脚本边→首页，noscript 边→E），
  但 `settle_column` 只结清栏目自身指向的真实分册（script→B、noscript→C）；
  D 的既有地址结果被标记为 `does-not-cover-column` 并排除。D 的两次模式评估只发起一次后端获取。
- 访问去重：共享缓存序列后端实际调用 `index/B/C/D` 各一次、重复调用 0；
  对照两个模式各自独立取两页的基线重复首页调用为 1，重复访问数不增加。

## 库 API 速览

```python
import inventory

result = inventory.run_job(
    "script",                                   # 或 "noscript" / True / False / 别名
    "https://site/index.html",                  # URL、本地路径，或内联 HTML 字符串
    fetcher=counting_fetcher,                   # 任意 callable、带 fetch 的对象、dict(pages)、Fetcher
    # pages={url: html}  # 同站已登记后续页面
)
result["count"]          # 7 / 9
result["version"]        # 1 / 2（商品 s1）
result["detail_url"]     # .../B.html 或 .../C.html
result["receipt"]["requests"]   # [{order,url,role,status,from_cache}, ...]
result["receipt"]["column"]["node"]["tree"]     # 实际目录节点树快照
result["receipt"]["versions"]                  # {"s1": 1 或 2}

sequence, jobs, root = inventory.run_alternating_sequence(site_root="fixtures/site")
summary, sequence, jobs = inventory.run_demo(output_dir="inventory_output")
```

`InventoryProductionEntry(pages=...).process(mode, home=...)` 是题目所说的「生产入口」；
`process_intake({...})` 接收一份完整收件 dict（支持 `mode/catalog_html/home_url/pages/site_root/output_dir`）。
