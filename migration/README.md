# 目录入库 JMESPath → JSONPath 迁移清单与回放工具

本目录是一次**可复查的配置迁移**工作产物：把目录入库 Parsel 配置中一部分 JMESPath
抽取迁到 Parsel 已接入的 JSONPath 后端，并用新旧两版在真实原记录上并行回放、逐字段
比对后给出每条配置的迁移/保留结论。

- 清单（输入）：[`manifest.json`](manifest.json)
- 回放报告（生成，优先阅读）：[`reports/replay-report.md`](reports/replay-report.md)
- 机器可读回放记录：[`reports/replay-latest.json`](reports/replay-latest.json)
- 配置决策：[`reports/decisions.json`](reports/decisions.json)
- 旧版已发布值快照：[`reports/published-old-snapshot.json`](reports/published-old-snapshot.json)
- 工具包：仓库根目录 [`catalog_migration/`](../catalog_migration)
- 测试：[`tests/test_catalog_migration.py`](../tests/test_catalog_migration.py)

## 迁移规则（与任务要求一一对应）

1. **每条字段同时给出旧查询、新查询**，并在同一父记录上给出**对照字段**
   `parent.key`（如 `product_id`），用于成员存在性识别与父记录归属配回。
2. 比对五个维度：**值、类型（`0`≠`false`、int≠float）、顺序、父记录归属、空值语义**
   （显式 `null` / 缺键 / `0` / `false` 严格区分）。
3. 比对在**父记录内相对执行**（`relative_old` / `relative_new`），不使用扁平投影按位置
   `zip` 配回；朴素位置配回仅作为诊断输出，用来证明错位风险。
4. 支持 Parsel 的两种可选 JSONPath 后端：`jsonpath-rfc9535`（Parsel 优先）与
   `python-jsonpath`（strict RFC 9535 模式）。每次回放记录实际执行的
   `engine/backend/version`；某后端未安装时如实标记 `not run`，并对查询做 RFC 9535
   公共子集静态一致性审计，绝不伪称执行。
5. **原子决策**：同一配置内任一字段出现父项匹配、空值语义或排序偏差（或已安装后端间
   结果不一致），整条配置保留旧 JMESPath；其他已验配置不受影响、仍可迁移。
6. 每次回放生成旧版**已发布值快照**（含清单/记录 SHA-256）；`verify-snapshot` 重开旧
   配置重跑旧查询即可核对已发布值。

## 样本记录（真实原记录形状的固化样本）

| 文件 | 用途 | 覆盖要点 |
| --- | --- | --- |
| `records/catalog_core.json` | `CAT-CORE-001` JSON 直取 | `price=0`、`is_active=false`、标签数组重复 `sale`/`gift` 与顺序 |
| `records/catalog_escaped.html` | `CAT-HTML-ESC-003` HTML 文本节点内嵌转义 JSON | `&quot;`/`&lt;`/`&amp;` 转义层、正确片段 `#embedded-catalog`、两个诱饵片段、富文本字符串逐字符比对、`0`/`false`/重复值 |
| `records/catalog_trap.json` | `CAT-CLEAR-TRAP-002`、`CAT-FILTER-NULL-004` | P-2002 显式 `null` 应清空、P-2004 缺键应保留、P-2005=`0`、P-2001/P-2003 重复值 `100` |
| `records/edge_cases.json` | 边界响应矩阵 | 同响应内含 `0`、`false`、显式 `null`、缺键、数组内重复值 |

## 本轮结论（由回放真实生成，见 `reports/decisions.json`）

| 配置 | 来源 | 决策 | 依据 |
| --- | --- | --- | --- |
| `CAT-CORE-001` 商品主档字段 | JSON | 🟢 **迁移** `jsonpath` | 4 个字段在 `python-jsonpath 2.0.2`（strict）上值/类型/顺序/父归属全部一致，Parsel `Selector.jsonpath` 交叉核对一致；查询仅用 RFC 9535 公共子集，`jsonpath-rfc9535` 预期同结果 |
| `CAT-HTML-ESC-003` 转义 HTML 内嵌 JSON | HTML | 🟢 **迁移** `jsonpath` | 先定位 `#embedded-catalog/text()` 正确片段，经 Parsel/lxml 实体解码再解析内嵌 JSON；6 个字段（含转义富文本、`0`、`false`、重复标签）两版逐值相等；诱饵片段不会被选中 |
| `CAT-CLEAR-TRAP-002` 清仓价配回陷阱 | JSON | 🟠 **整条保留旧版** | JMESPath 扁平投影 `products[*].clearance_price` 丢弃 null 结果得 `[100,100,0]`，JSONPath 节点为 `[100,null,100,0]`；朴素 zip 把 P-2002 的显式清空掩盖成 P-2003 的重复值 `100`，并使 P-2003 错得 `0`；新版扁平节点按位置配回又把 P-2005 的 `0` 落到缺键的 P-2004。父键化明细显示 P-2002 旧版经 Parsel JMES 得到 0 个节点（动作退化为 preserve），新版正确得到 null 节点并触发 clear |
| `CAT-FILTER-NULL-004` 空值过滤成员 | JSON | 🟠 **整条保留旧版** | JMESPath `products[?clearance_price == null]` 同时命中显式 null 的 P-2002 与缺键的 P-2004（`['P-2002','P-2004']`）；RFC 9535 JSONPath 过滤 `[?(@.clearance_price == null)]` 只命中显式 null 的 P-2002。父项成员集合与空值语义偏差，且该查询含过滤语法，跨后端需实跑复核 |

> 本快照回放环境（仓库 `.venv`，Python 3.12 + Parsel 1.12.1）实际安装并运行了
> `python-jsonpath 2.0.2`（strict）；`jsonpath-rfc9535` 当时未安装，报告中对其标记为
> 未运行并给出静态子集结论。在装有两个后端的环境重跑同一命令，矩阵会自动补出
> `jsonpath-rfc9535` 的真实结果与后端间一致性判定。

### 回放中实测到的关键语义差异

- JMESPath 扁平投影会**丢弃值为 null 的投影结果**（显式 `null` 与缺键皆然），但保留
  `0`、`false`、`""`、`[]` 等假值。
- JSONPath（RFC 9535）路径对**显式 null 产生一个值为 `None` 的节点**，对**缺键产生零节点**；
  因此 `Selector.jsonpath("$.a")` 在 `{"a": null}` 上返回 1 个 root 为 `None` 的
  Selector，而 `Selector.jmespath("a")` 返回空 SelectorList——这正是接收库
  “显式 null 清空 / 缺列保留”契约必须在迁移中显式核对的原因。
- 空值过滤在两套语法下成员集合不同（见 `CAT-FILTER-NULL-004`）。

## 运行与复查

```sh
# 1) 环境（仓库 .venv 已含 parsel/jmespath/lxml；如需完整双后端矩阵再装）
.venv/bin/python -m pip install "jsonpath-rfc9535>=0.1.0" "python-jsonpath>=2.0.0"
# 离线环境无法安装时，工具会自动只用已安装后端并如实标注缺失后端。

# 2) 全量回放，刷新 migration/reports/ 下四类产物
.venv/bin/python -m catalog_migration.replay replay \
  --manifest migration/manifest.json \
  --records-root migration \
  --out migration/reports

# 3) 按旧配置重开，核对已发布值快照（应 ok=true，0 差异）
.venv/bin/python -m catalog_migration.replay verify-snapshot \
  --manifest migration/manifest.json \
  --records-root migration \
  --snapshot migration/reports/published-old-snapshot.json

# 4) 运行迁移套件（23 个测试，含真实引擎与端到端回放）
.venv/bin/python -m pytest -q -o addopts= tests/test_catalog_migration.py
```

也可用系统 Python 3.14（自带 `python-jsonpath`、lxml、jmespath）跨解释器验证：

```sh
PYTHONPATH=. /usr/local/bin/python3 -m pytest -q -o addopts= \
  -p no:rerunfailures -p no:cacheprovider tests/test_catalog_migration.py
```

### 复查清单

- 打开 `reports/replay-report.md`：结论摘要表、边界响应表、每条配置的字段级比对、
  后端矩阵、陷阱错配表与父键化明细、快照核对结果。
- 在 `reports/replay-latest.json` 中检查每条 `field_reports[*].old/ new_by_backend`
  的 `backend`、`version`、`values`、`checks`、`reasons`，以及顶层
  `environment.jsonpath_backends` 与 `ran_backends`。
- 篡改任一快照条目后 `verify-snapshot` 必须报 `ok=false`（测试已覆盖）。
- 切换/补装后端后重跑：已迁移配置在两个后端上都应一致；保留配置的阻断原因应仍可
  复现，除非按“下一轮建议”改写查询。

## 下一轮建议（针对暂留配置）

1. `CAT-CLEAR-TRAP-002`：新配置改为**父记录内相对查询**（先 `$.products[*]` 取得父记录，
   再对每个父记录执行 `$.clearance_price`），并把“显式 null → clear / 缺键 → preserve”
   写进接收库契约测试；双后端回放一致后再迁入第二轮。
2. `CAT-FILTER-NULL-004`：与接收库确认待清空成员以**显式 null** 为准，采用
   `$.products[?(@.clearance_price == null)].product_id`，并在安装
   `jsonpath-rfc9535` 的环境完成跨后端过滤结果复核。
3. 迁移期间新旧两版继续并行回放；每条回放归档 `run_id`、版本与后端，旧版快照保持可核对。

## 目录职责

- `catalog_migration/model.py`：清单模型与校验。
- `catalog_migration/backends.py`：JMESPath 与两种 JSONPath 后端适配、环境/版本探测、
  Parsel `Selector.jsonpath` 保真交叉核对。
- `catalog_migration/fragments.py`：JSON 记录加载与 HTML 正确片段定位/实体解码/内嵌 JSON 解析。
- `catalog_migration/policy.py`：接收库缺列保留/显式 null 清空动作模型与严格类型标签。
- `catalog_migration/compare.py`：严格深比较、父键化行比对、朴素配回错位诊断。
- `catalog_migration/gate.py`：后端矩阵评估与整条配置原子迁移/保留决策。
- `catalog_migration/edge_matrix.py`：五类边界值真实回放矩阵。
- `catalog_migration/snapshot.py`：旧版发布快照与重开核对。
- `catalog_migration/report.py` / `replay.py`：Markdown 报告渲染与 CLI 编排。
