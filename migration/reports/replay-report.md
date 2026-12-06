# 目录入库 JMESPath → JSONPath 迁移回放报告

- 回放编号：`20261206T200050Z-fbfcac`
- 生成时间（UTC）：2026-12-06T20:00:50.169424+00:00
- 清单：`migration/manifest.json`（schema `catalog-migration-manifest/1`）
- Python：`3.12.13`（`/Users/guo/Documents/GSB/1109/batches/personal-116-20261207/control/questions/GSB1109-PERSONAL-62814/workspace/.venv/bin/python`）
- Parsel：`1.12.1` @ `/Users/guo/Documents/GSB/1109/batches/personal-116-20261207/control/questions/GSB1109-PERSONAL-62814/workspace/parsel/__init__.py`
- JMESPath：`1.1.0`
- Parsel 接入的 JSONPath 后端：`jsonpath-rfc9535` 未安装（rfc9535）；`python-jsonpath` 已安装 2.0.2（strict-rfc9535）
- 本次实际运行的 JSONPath 后端：`python-jsonpath`

## 结论摘要

| 配置 | 标题 | 来源 | 决策 | 阻断原因数 | 实跑后端 |
| --- | --- | --- | --- | --- | --- |
| `CAT-CORE-001` | 商品主档标量与标签字段（JSON 响应直取） | json | 🟢 迁移新版 JSONPath | 0 | python-jsonpath |
| `CAT-HTML-ESC-003` | 商品页 HTML 转义文本节点中的内嵌 JSON | html_embedded_json | 🟢 迁移新版 JSONPath | 0 | python-jsonpath |
| `CAT-CLEAR-TRAP-002` | 清仓价扁平投影的父记录配回陷阱（暂留旧版） | json | 🟠 整条保留旧 JMESPath | 4 | python-jsonpath |
| `CAT-FILTER-NULL-004` | 按空值过滤待清空商品的成员查询（暂留旧版） | json | 🟠 整条保留旧 JMESPath | 2 | python-jsonpath |

汇总：**2** 条配置通过并迁移；**2** 条配置按原子策略整条保留旧版。

## 后端矩阵与默认优先级

Parsel 的 `_jsonpath_backend()` 优先使用 `jsonpath-rfc9535`，缺失时回退到
`python-jsonpath` 的 strict（RFC 9535）环境。每条配置在某个后端通过后，下表说明另一后端
能否给出相同结果；未在本回放环境安装的后端不会被伪称执行，而是给出查询语法子集的
静态一致性结论与实跑复核命令。

## 边界响应验证（0 / false / 显式 null / 缺键 / 重复值）

样本：`records/edge_cases.json`（5 个父记录项）

| 场景 | 旧 JMESPath 输出 | 新 JSONPath 输出（按后端） | 关键断言 |
| --- | --- | --- | --- |
| zero<br>真实 0 值必须作为值保留，不得被当作缺列或空 | `[0, 1, 2, 3, 4]` （5 节点，类型 ['int', 'int', 'int', 'int', 'int']） | `python-jsonpath`: [0, 1, 2, 3, 4] | matches_expected=✅ 一致；old_matches_expected=✅ 一致 |
| false<br>真实 false 必须保留且类型为 bool，不得与 0 混淆 | `[true, false, true, true, false]` （5 节点，类型 ['bool', 'bool', 'bool', 'bool', 'bool']） | `python-jsonpath`: [true, false, true, true, false] | matches_expected=✅ 一致；old_matches_expected=✅ 一致 |
| explicit_null<br>显式 null：JMESPath 扁平投影丢弃 null 结果；JSONPath 保留一个 null 节点 | `[]` （0 节点，类型 []） | `python-jsonpath`: [null] | matches_expected=✅ 一致；old_matches_expected=✅ 一致 |
| missing_key<br>缺键：两种查询都不产生节点/结果，与显式 null 不同 | `[]` （0 节点，类型 []） | `python-jsonpath`: [] | matches_expected=✅ 一致；old_matches_expected=✅ 一致 |
| duplicate_array_values<br>数组内重复值（sale 多次）必须保留次数与顺序 | `[["zero", "keep"], ["bool", "keep"], ["null", "clear"], ["missing", "preserve"], ["sale", "sale", "new", "sale"]]` （5 节点，类型 ['array', 'array', 'array', 'array', 'array']） | `python-jsonpath`: [["zero", "keep"], ["bool", "keep"], ["null", "clear"], ["missing", "preserve"], ["sale", "sale", "new", "sale"]] | duplicates_preserved=✅ 一致 |

> 关键事实（本环境真实执行）：JMESPath 扁平投影 `items[*].cleared_column` 会丢弃显式 null 与缺键对应的 null 结果（输出 `[]`）；JSONPath `$.items[*].cleared_column` 保留一个显式 null 节点（输出 `[null]`），而缺键仍为零节点。`0` 与 `false` 在两版中均保留且类型分别为 int/bool；数组重复值保持次数与顺序。

## 配置 `CAT-CORE-001` — 商品主档标量与标签字段（JSON 响应直取）

- 记录：`migration/records/catalog_core.json`（json）
- 接收库语义 profile：`explicit_null_clears`
- 父记录对照字段：`product_id`（商品父记录对照字段（与被抽取成员同处一个父记录））；父集合 JMESPath `products` / JSONPath `$.products[*]`
- 决策：🟢 **migrate_new_jsonpath** —— 所有字段在实跑后端上值/类型/顺序/父归属/空值语义一致。
- 复核备注：字段均为父记录上必然存在的成员，无 null/缺键歧义；查询只使用 RFC 9535 公共子集（点号成员、[*] 通配），两后端语义一致。clearance_price 的 null/缺键陷阱见 CAT-CLEAR-TRAP-002，不在本配置迁移范围。

### 字段级比对

| 字段 | 旧查询（JMESPath） | 新查询（JSONPath） | 旧输出 | 新输出/后端 | 检查 | 原因 |
| --- | --- | --- | --- | --- | --- | --- |
| `product_id` | `products[*].product_id` | `$.products[*].product_id` | `["P-1001", "P-1002", "P-1003", "P-1004"]` | `python-jsonpath`: `["P-1001", "P-1002", "P-1003", "P-1004"]` | flat值 ✅ 一致<br>父键值 ✅ 一致<br>空值 ✅ 一致<br>配回安全 ✅ 一致<br>Parsel 保真 ✅ 一致 | 无 |
| `price` | `products[*].price` | `$.products[*].price` | `[0, 49.5, 12, 0]` | `python-jsonpath`: `[0, 49.5, 12, 0]` | flat值 ✅ 一致<br>父键值 ✅ 一致<br>空值 ✅ 一致<br>配回安全 ✅ 一致<br>Parsel 保真 ✅ 一致 | 无 |
| `is_active` | `products[*].is_active` | `$.products[*].is_active` | `[false, true, true, true]` | `python-jsonpath`: `[false, true, true, true]` | flat值 ✅ 一致<br>父键值 ✅ 一致<br>空值 ✅ 一致<br>配回安全 ✅ 一致<br>Parsel 保真 ✅ 一致 | 无 |
| `tags` | `products[*].tags` | `$.products[*].tags` | `[["home", "sale"], ["bag", "sale", "sale"], ["kitchen"], ["collector", "gift", "gift"]]` | `python-jsonpath`: `[["home", "sale"], ["bag", "sale", "sale"], ["kitchen"], ["collector", "gift", "gift"]]` | flat值 ✅ 一致<br>父键值 ✅ 一致<br>空值 ✅ 一致<br>配回安全 ✅ 一致<br>Parsel 保真 ✅ 一致 | 无 |

#### 后端矩阵 — 字段 `product_id`

| 后端 | 本次状态 | 与旧版值一致 | 类型一致 | 顺序一致 | 节点数一致 | 结论 |
| --- | --- | --- | --- | --- | --- | --- |
| `python-jsonpath` | 已运行（2.0.2） | ✅ 一致 | ✅ 一致 | ✅ 一致 | ✅ 一致 | 同结果 |
| `jsonpath-rfc9535` | 未安装/未运行 | — | — | — | — | 未运行（静态公共子集一致） |

#### 后端矩阵 — 字段 `price`

| 后端 | 本次状态 | 与旧版值一致 | 类型一致 | 顺序一致 | 节点数一致 | 结论 |
| --- | --- | --- | --- | --- | --- | --- |
| `python-jsonpath` | 已运行（2.0.2） | ✅ 一致 | ✅ 一致 | ✅ 一致 | ✅ 一致 | 同结果 |
| `jsonpath-rfc9535` | 未安装/未运行 | — | — | — | — | 未运行（静态公共子集一致） |

#### 后端矩阵 — 字段 `is_active`

| 后端 | 本次状态 | 与旧版值一致 | 类型一致 | 顺序一致 | 节点数一致 | 结论 |
| --- | --- | --- | --- | --- | --- | --- |
| `python-jsonpath` | 已运行（2.0.2） | ✅ 一致 | ✅ 一致 | ✅ 一致 | ✅ 一致 | 同结果 |
| `jsonpath-rfc9535` | 未安装/未运行 | — | — | — | — | 未运行（静态公共子集一致） |

#### 后端矩阵 — 字段 `tags`

| 后端 | 本次状态 | 与旧版值一致 | 类型一致 | 顺序一致 | 节点数一致 | 结论 |
| --- | --- | --- | --- | --- | --- | --- |
| `python-jsonpath` | 已运行（2.0.2） | ✅ 一致 | ✅ 一致 | ✅ 一致 | ✅ 一致 | 同结果 |
| `jsonpath-rfc9535` | 未安装/未运行 | — | — | — | — | 未运行（静态公共子集一致） |

## 配置 `CAT-HTML-ESC-003` — 商品页 HTML 转义文本节点中的内嵌 JSON

- 记录：`migration/records/catalog_escaped.html`（html_embedded_json）
- 接收库语义 profile：`explicit_null_clears`
- 父记录对照字段：`product_id`（内嵌 JSON 中商品父记录对照字段）；父集合 JMESPath `products` / JSONPath `$.products[*]`
- HTML 片段选择：`//div[@id='embedded-catalog']/text()`（index=0）
- 解码方式：lxml/parsel 文本节点实体会解码（&quot; -> "，&lt; -> <，&amp; -> &）
- 源文含 HTML 转义标记：✅ 一致
- 诱饵片段核对：`//div[@id='decoy-catalog']/text()` → 1 个文本节点；`//script[@id='inline-decoy']/text()` → 1 个文本节点
- 正确片段解析预览：`"{\"feed\":\"catalog-html-escaped\",\"batch_id\":\"B-20261207-HTML\",\"products\":[{\"product_id\":\"P-5001\",\"name\":\"回声蓝牙音箱\",\"price\":0,\"is_active\":false,\"tags\":[\"audio\",\"sale\",\"sale\"…`
- 决策：🟢 **migrate_new_jsonpath** —— 所有字段在实跑后端上值/类型/顺序/父归属/空值语义一致。
- 复核备注：旧流程为 Parsel XPath 取文本节点后接 JMESPath；新流程为同一文本节点解析内嵌 JSON 后接 JSONPath。片段选择与解码是比对前提。

### 字段级比对

| 字段 | 旧查询（JMESPath） | 新查询（JSONPath） | 旧输出 | 新输出/后端 | 检查 | 原因 |
| --- | --- | --- | --- | --- | --- | --- |
| `product_id` | `products[*].product_id` | `$.products[*].product_id` | `["P-5001", "P-5002", "P-5003"]` | `python-jsonpath`: `["P-5001", "P-5002", "P-5003"]` | flat值 ✅ 一致<br>父键值 ✅ 一致<br>空值 ✅ 一致<br>配回安全 ✅ 一致<br>Parsel 保真 ✅ 一致 | 无 |
| `name` | `products[*].name` | `$.products[*].name` | `["回声蓝牙音箱", "羊毛混纺围巾", "黄铜书签套装"]` | `python-jsonpath`: `["回声蓝牙音箱", "羊毛混纺围巾", "黄铜书签套装"]` | flat值 ✅ 一致<br>父键值 ✅ 一致<br>空值 ✅ 一致<br>配回安全 ✅ 一致<br>Parsel 保真 ✅ 一致 | 无 |
| `price` | `products[*].price` | `$.products[*].price` | `[0, 129.9, 25]` | `python-jsonpath`: `[0, 129.9, 25]` | flat值 ✅ 一致<br>父键值 ✅ 一致<br>空值 ✅ 一致<br>配回安全 ✅ 一致<br>Parsel 保真 ✅ 一致 | 无 |
| `is_active` | `products[*].is_active` | `$.products[*].is_active` | `[false, true, true]` | `python-jsonpath`: `[false, true, true]` | flat值 ✅ 一致<br>父键值 ✅ 一致<br>空值 ✅ 一致<br>配回安全 ✅ 一致<br>Parsel 保真 ✅ 一致 | 无 |
| `tags` | `products[*].tags` | `$.products[*].tags` | `[["audio", "sale", "sale"], ["apparel", "winter"], ["stationery", "gift", "gift"]]` | `python-jsonpath`: `[["audio", "sale", "sale"], ["apparel", "winter"], ["stationery", "gift", "gift"]]` | flat值 ✅ 一致<br>父键值 ✅ 一致<br>空值 ✅ 一致<br>配回安全 ✅ 一致<br>Parsel 保真 ✅ 一致 | 无 |
| `description` | `products[*].description` | `$.products[*].description` | `["<strong>清仓</strong> & 包邮", "<em>手工</em>织造，含 30% 羊毛", "刻字服务 <b>免费</b>"]` | `python-jsonpath`: `["<strong>清仓</strong> & 包邮", "<em>手工</em>织造，含 30% 羊毛", "刻字服务 <b>免费</b>"]` | flat值 ✅ 一致<br>父键值 ✅ 一致<br>空值 ✅ 一致<br>配回安全 ✅ 一致<br>Parsel 保真 ✅ 一致 | 无 |

#### 后端矩阵 — 字段 `product_id`

| 后端 | 本次状态 | 与旧版值一致 | 类型一致 | 顺序一致 | 节点数一致 | 结论 |
| --- | --- | --- | --- | --- | --- | --- |
| `python-jsonpath` | 已运行（2.0.2） | ✅ 一致 | ✅ 一致 | ✅ 一致 | ✅ 一致 | 同结果 |
| `jsonpath-rfc9535` | 未安装/未运行 | — | — | — | — | 未运行（静态公共子集一致） |

#### 后端矩阵 — 字段 `name`

| 后端 | 本次状态 | 与旧版值一致 | 类型一致 | 顺序一致 | 节点数一致 | 结论 |
| --- | --- | --- | --- | --- | --- | --- |
| `python-jsonpath` | 已运行（2.0.2） | ✅ 一致 | ✅ 一致 | ✅ 一致 | ✅ 一致 | 同结果 |
| `jsonpath-rfc9535` | 未安装/未运行 | — | — | — | — | 未运行（静态公共子集一致） |

#### 后端矩阵 — 字段 `price`

| 后端 | 本次状态 | 与旧版值一致 | 类型一致 | 顺序一致 | 节点数一致 | 结论 |
| --- | --- | --- | --- | --- | --- | --- |
| `python-jsonpath` | 已运行（2.0.2） | ✅ 一致 | ✅ 一致 | ✅ 一致 | ✅ 一致 | 同结果 |
| `jsonpath-rfc9535` | 未安装/未运行 | — | — | — | — | 未运行（静态公共子集一致） |

#### 后端矩阵 — 字段 `is_active`

| 后端 | 本次状态 | 与旧版值一致 | 类型一致 | 顺序一致 | 节点数一致 | 结论 |
| --- | --- | --- | --- | --- | --- | --- |
| `python-jsonpath` | 已运行（2.0.2） | ✅ 一致 | ✅ 一致 | ✅ 一致 | ✅ 一致 | 同结果 |
| `jsonpath-rfc9535` | 未安装/未运行 | — | — | — | — | 未运行（静态公共子集一致） |

#### 后端矩阵 — 字段 `tags`

| 后端 | 本次状态 | 与旧版值一致 | 类型一致 | 顺序一致 | 节点数一致 | 结论 |
| --- | --- | --- | --- | --- | --- | --- |
| `python-jsonpath` | 已运行（2.0.2） | ✅ 一致 | ✅ 一致 | ✅ 一致 | ✅ 一致 | 同结果 |
| `jsonpath-rfc9535` | 未安装/未运行 | — | — | — | — | 未运行（静态公共子集一致） |

#### 后端矩阵 — 字段 `description`

| 后端 | 本次状态 | 与旧版值一致 | 类型一致 | 顺序一致 | 节点数一致 | 结论 |
| --- | --- | --- | --- | --- | --- | --- |
| `python-jsonpath` | 已运行（2.0.2） | ✅ 一致 | ✅ 一致 | ✅ 一致 | ✅ 一致 | 同结果 |
| `jsonpath-rfc9535` | 未安装/未运行 | — | — | — | — | 未运行（静态公共子集一致） |

## 配置 `CAT-CLEAR-TRAP-002` — 清仓价扁平投影的父记录配回陷阱（暂留旧版）

- 记录：`migration/records/catalog_trap.json`（json）
- 接收库语义 profile：`explicit_null_clears`
- 父记录对照字段：`product_id`（商品父记录对照字段）；父集合 JMESPath `products` / JSONPath `$.products[*]`
- 决策：🟠 **retain_old_jmespath** —— 整条配置保留旧 JMESPath 查询。阻断项：
  - 字段 `clearance_price`：`null_semantics_drift`（explicit null vs missing-key semantics differ）
  - 字段 `clearance_price`：`parent_reattach_hazard`（positional flat-projection reattachment misroutes values）
  - 字段 `clearance_price`：`type_drift`（value types differ (e.g. 0 vs false, int vs float)）
  - 字段 `clearance_price`：`value_drift`（flat/keyed values differ between JMESPath and JSONPath）
- 复核备注：本轮回放预期判定 retained_old：扁平投影节点数/位置不能作为配回依据；需先改为父记录内相对查询并与接收库空值契约联调，再进入下一轮迁移。

### 字段级比对

| 字段 | 旧查询（JMESPath） | 新查询（JSONPath） | 旧输出 | 新输出/后端 | 检查 | 原因 |
| --- | --- | --- | --- | --- | --- | --- |
| `product_id` | `products[*].product_id` | `$.products[*].product_id` | `["P-2001", "P-2002", "P-2003", "P-2004", "P-2005"]` | `python-jsonpath`: `["P-2001", "P-2002", "P-2003", "P-2004", "P-2005"]` | flat值 ✅ 一致<br>父键值 ✅ 一致<br>空值 ✅ 一致<br>配回安全 ✅ 一致<br>Parsel 保真 ✅ 一致 | 无 |
| `clearance_price` | `products[*].clearance_price` | `$.products[*].clearance_price` | `[100, 100, 0]` | `python-jsonpath`: `[100, null, 100, 0]` | flat值 ❌ 偏差<br>父键值 ✅ 一致<br>空值 ❌ 偏差<br>配回安全 ❌ 偏差<br>Parsel 保真 ✅ 一致 | `null_semantics_drift`, `parent_reattach_hazard`, `type_drift`, `value_drift` |

#### 后端矩阵 — 字段 `product_id`

| 后端 | 本次状态 | 与旧版值一致 | 类型一致 | 顺序一致 | 节点数一致 | 结论 |
| --- | --- | --- | --- | --- | --- | --- |
| `python-jsonpath` | 已运行（2.0.2） | ✅ 一致 | ✅ 一致 | ✅ 一致 | ✅ 一致 | 同结果 |
| `jsonpath-rfc9535` | 未安装/未运行 | — | — | — | — | 未运行（静态公共子集一致） |

#### 后端矩阵 — 字段 `clearance_price`

| 后端 | 本次状态 | 与旧版值一致 | 类型一致 | 顺序一致 | 节点数一致 | 结论 |
| --- | --- | --- | --- | --- | --- | --- |
| `python-jsonpath` | 已运行（2.0.2） | ❌ 偏差 | ❌ 偏差 | ❌ 偏差 | ❌ 偏差 | 存在偏差 |
| `jsonpath-rfc9535` | 未安装/未运行 | — | — | — | — | 未运行（静态公共子集一致） |

### 父记录配回陷阱诊断（位置 zip 不可信）

下列诊断对旧/新扁平投影分别执行 `zip(父键, 扁平值)` 的朴素配回，再与按 `parent.key` 在同一父记录内得到的权威归属逐行比对。

#### 字段 `clearance_price`

旧版 JMESPath 扁平投影按位置配回的错配：

| 被配到的父键 | 位置上的扁平值 | 父记录真实状态/动作 | 错配类型 |
| --- | --- | --- | --- |
| `P-2002` | `100` | null / clear | `clear_masked_or_rerouted` |
| `P-2003` | `0` | value:int / set | `value_crossed_parents` |

新版 `python-jsonpath` 扁平节点按位置配回同样存在错配：

| 被配到的父键 | 位置上的节点值 | 父记录真实状态/动作 | 错配类型 |
| --- | --- | --- | --- |
| `P-2004` | `0` | absent / preserve | `value_landed_on_missing_parent` |

结论：节点数对上也不能按位置配回；必须以 `parent.key` 为对照字段在同一父记录内执行相对查询（`relative_old`/`relative_new`）。该偏差触发整条配置保留旧版。

父键化回放明细（权威归属，逐父记录比对源状态、旧版动作与新版节点状态）：

| 父键 | 源成员状态/动作 | 旧 JMES 原始值/动作 | 新 JSONPath 状态/动作（每后端） |
| --- | --- | --- | --- |
| `P-2001` | value:int / set（源值 100） | `100` / set（Parsel 节点数 1） | `python-jsonpath`: 节点1，值 `100`，状态 value:int，动作 set |
| `P-2002` | null / clear（源值 null） | `null` / preserve（Parsel 节点数 0） | `python-jsonpath`: 节点1，值 `null`，状态 null，动作 clear |
| `P-2003` | value:int / set（源值 100） | `100` / set（Parsel 节点数 1） | `python-jsonpath`: 节点1，值 `100`，状态 value:int，动作 set |
| `P-2004` | absent / preserve（源值 ⟨缺键⟩） | `null` / preserve（Parsel 节点数 0） | `python-jsonpath`: 节点0，值 `null`，状态 absent，动作 preserve |
| `P-2005` | value:int / set（源值 0） | `0` / set（Parsel 节点数 1） | `python-jsonpath`: 节点1，值 `0`，状态 value:int，动作 set |

## 配置 `CAT-FILTER-NULL-004` — 按空值过滤待清空商品的成员查询（暂留旧版）

- 记录：`migration/records/catalog_trap.json`（json）
- 接收库语义 profile：`explicit_null_clears`
- 父记录对照字段：`product_id`（商品父记录对照字段）；父集合 JMESPath `products` / JSONPath `$.products[*]`
- 决策：🟠 **retain_old_jmespath** —— 整条配置保留旧 JMESPath 查询。阻断项：
  - 字段 `null_clear_candidates`：`filter_membership_drift`（filter-selected member set differs）
  - 字段 `null_clear_candidates`：`parent_attribution_mismatch`（parent-key attribution or membership differs）
- 复核备注：本轮回放预期判定 retained_old：空值过滤的成员语义在 JMESPath 与 JSONPath 间不一致；需与接收库确认应以显式 null 为准后，改用 JSONPath 过滤并补跨后端复核。

### 字段级比对

| 字段 | 旧查询（JMESPath） | 新查询（JSONPath） | 旧输出 | 新输出/后端 | 检查 | 原因 |
| --- | --- | --- | --- | --- | --- | --- |
| `null_clear_candidates` | `products[?clearance_price == null].product_id` | `$.products[?(@.clearance_price == null)].product_id` | `["P-2002", "P-2004"]` | `python-jsonpath`: `["P-2002"]` | flat值 ❌ 偏差<br>父键值 ❌ 偏差<br>空值 ❌ 偏差<br>配回安全 ✅ 一致<br>Parsel 保真 ✅ 一致 | `filter_membership_drift`, `parent_attribution_mismatch` |

#### 后端矩阵 — 字段 `null_clear_candidates`

| 后端 | 本次状态 | 与旧版值一致 | 类型一致 | 顺序一致 | 节点数一致 | 结论 |
| --- | --- | --- | --- | --- | --- | --- |
| `python-jsonpath` | 已运行（2.0.2） | ❌ 偏差 | ❌ 偏差 | ❌ 偏差 | ❌ 偏差 | 存在偏差 |
| `jsonpath-rfc9535` | 未安装/未运行 | — | — | — | — | 未运行（需实跑复核） |

## 旧版已发布值快照与重开核对

- 快照文件：`migration/reports/published-old-snapshot.json`
- 快照 schema：`catalog-migration-published-snapshot/1`，条目数：`45`
- 清单 SHA-256：`e4f2d5e2ddb94b1c5b514dd8cda01d7f1e7061141658c318ceb2eff115a9dc5a`
- 记录 SHA-256：
  - `migration/records/catalog_core.json`：`c455eef2e6cdd5917bb2431a611de8e03056ac9782644283e29313eafcc1682f`
  - `migration/records/catalog_escaped.html`：`ec91481017c9366218f8c452e5aad3bf2315c2a5708ac08797b0dd7691cef55e`
  - `migration/records/catalog_trap.json`：`0d038f99a39cbf8dbb35949561963456c9993919e6a01bb878b4b87808e8ded8`
- `verify-snapshot` 重开旧配置核对：✅ 通过，已发布值可复核（45 条，差异 0 处）

## 复现与复查命令

```sh
# 使用仓库 .venv（含 jmespath/lxml/parsel；JSONPath 后端按需安装）
.venv/bin/python -m catalog_migration.replay replay \
  --manifest migration/manifest.json \
  --records-root migration \
  --out migration/reports

# 仅核对旧版已发布快照（按旧配置重开）
.venv/bin/python -m catalog_migration.replay verify-snapshot \
  --manifest migration/manifest.json \
  --records-root migration \
  --snapshot migration/reports/published-old-snapshot.json

# 迁移工具测试
.venv/bin/python -m pytest -q -o addopts= tests/test_catalog_migration.py
```

## 迁移处置总览

- `CAT-CORE-001`：本轮迁移到 JSONPath；上线后仍并行回放旧查询一段时间，每条回放记录版本与后端。
- `CAT-HTML-ESC-003`：本轮迁移到 JSONPath；上线后仍并行回放旧查询一段时间，每条回放记录版本与后端。
- `CAT-CLEAR-TRAP-002`：暂留旧 JMESPath 查询；待解决 `null_semantics_drift`, `parent_reattach_hazard`, `type_drift`, `value_drift` 后按新一轮清单重放。
- `CAT-FILTER-NULL-004`：暂留旧 JMESPath 查询；待解决 `filter_membership_drift`, `parent_attribution_mismatch` 后按新一轮清单重放。

---
本报告由 `catalog_migration.report.render_markdown` 依据当次真实回放结果生成，请勿手改；
重跑 replay 即可刷新。
