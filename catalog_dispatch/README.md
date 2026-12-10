# catalog_dispatch

库存目录共享详情取数的协调组件（Python 标准库实现，无第三方依赖）。

它把题目中的值班场景落成可核对的行为模型：

- 两个分类等待**同一个解析后的详情地址**时，只发起一次底层请求（single-flight
  合并），两个订阅共享同一个 `FetchJob` 与同一份 `FetchResponse`。
- 值班一侧在服务器响应到达前调用 `Subscription.cancel()`，只移除该等待者；
  共享请求继续，另一侧仍在**原请求**上收到原物料。取消时间、剩余等待者、
  共享请求是否继续都写入 `CancelRecord`。
- 收货页上**相同的相对链接**在不同站点基址下用 `urllib.parse.urljoin`
  解析成不同绝对地址（`resolve_link(base_url, link)`），因此对应不同的
  实际取数与不同物料。
- 若两个等待者都已取消，晚到正文被记为 `OrphanRecord`，归属发起请求的旧
  班次，绝不写入 `begin_shift()` 之后新班次的台账或确认来源。
- `Category -> 来源 URL/物料` 的 `Confirmation` 关系跨班次保持。下一班次中
  第一分类的补发产生且仅产生一个新请求；第二分类直接复用已确认结果，不发
  新请求。每班新请求量等于该班真正启动的、仍有等待者的去重地址数。

## 运行完整场景（自带 36 项不变量自检）

```sh
.venv/bin/python scenario_demo.py
```

脚本用 `ScriptedTransport` + `threading.Event` 闸门保证取消严格发生在响应
到达之前，逐拍重演题目，并在仓库根写出 `audit_report.json`、打印中文核对
报告。退出码 0 表示全部不变量成立。

## 运行测试

```sh
.venv/bin/python -m unittest discover -s tests -v
# 或（若环境装有 pytest）
pytest tests/test_catalog_dispatch.py
```

测试覆盖：链接解析、同址合并、单边取消隔离、异基址异物料、双取消晚到正文
的班次隔离、跨班次关系保持与请求计数、六线程并发单请求、传输失败扇出、
JSON 报告、asyncio 取消桥接，以及场景脚本端到端。

## 最小用法

```python
import threading
from catalog_dispatch import CatalogCoordinator, Category, ScriptedTransport, resolve_link

base_a = "https://catalog-a.example/inventory/"
base_b = "https://receiving-b.example/goods/"
ref = "details/63040"
url_shared = resolve_link(base_a, ref)   # .../inventory/details/63040
url_other   = resolve_link(base_b, ref)   # .../goods/details/63040（另一物料）

gate = threading.Event()
transport = ScriptedTransport()
transport.script(url_shared, body=b"original material", material="原物料", gate=gate)

coord = CatalogCoordinator(transport=transport)
duty = Category("cat-a", "值班分类", base_url=base_a)
keeper = Category("cat-b", "留守分类", base_url=base_a)

sub_duty = coord.request(duty, link=ref)
sub_keeper = coord.request(keeper, link=ref)
transport.wait_for_call(url_shared)
sub_duty.cancel("响应到达前取消")          # 共享请求不受影响
gate.set()
response = sub_keeper.wait_result()       # 在原请求上交付
print(coord.render_report())              # 取数/来源/取消时点核对
```

## 主要对象

- `CatalogCoordinator`：合并、取消、班次、关系与审计的入口；别名
  `InventoryCatalog`、`RequestCoalescer`、`SharedDetailCoordinator` 等。
- `Subscription`：一次分类等待，`cancel()` / `wait()` / `wait_result()`。
- `ShiftRecord`：单班台账（`fetch_records`、`cancellations`、
  `confirmations`、`late_bodies`，`request_count`）。
- `AuditReport`：`actual_fetches`、`cancellations`、`category_sources`、
  `orphaned_late_bodies`、`requests_per_shift`，可 `to_json()` /
  `render_text()`。
- `ScriptedTransport`：可编排响应、闸门与调用日志的测试传输；
  `HttpTransport` 为真实 stdlib HTTP 传输。
- `AsyncCatalogCoordinator`：同一引擎的 asyncio 前端，取消等待任务会联动
  取消领域订阅并保持共享请求语义。

根目录的 `inventory.py` 是同一 API 的库存领域命名门面，便于
`import inventory` 使用。
