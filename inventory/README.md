# inventory — 同版本盘点读数（精确总数 + 稳定前两页预览）

本包在 PyMongo 之上实现任务描述的盘点页读模型，把四个历史故障逐一封死，并给出可执行的
证伪/证明手段：

- 精确总数与前两页预览来自**同一个已签发读版本**（MongoDB snapshot session 的
  `atClusterTime`），页间上架不会把旧总数和新预览混成一次结果；
- 排序始终带唯一键 tiebreaker `(sort_rank, _id)`，两件货排序值相同也不会让第二页
  重复第一件；
- 没有任何预览缓存：筛选结果为空且版本可证时返回 `EMPTY`（真实空店），不再读到旧预览；
- 一致视图暂时无法建立/验证时返回 `EVIDENCE_UNAVAILABLE` 并携带结构化 `EvidenceGap`，
  调用方据此区分**缺证**与**真实零件**（含真实空店）；
- 历史预览可用结果签发的 `issued_handle`（即版本令牌）按原版本重开；
- 无筛选估算看板继续走 `estimated_document_count()` 的宽松近似合同；
- 预览查询只投影展示字段（不取 `body` 等大正文），二十次窄查询的实际读取/解码
  BSON 字节量在百万级大字段档案下远低于旧版整批全字段读取的 1/5，且与同版全量
  查询逐项一致。

## 快速验证

```sh
# 离线全量验收（确定性内存读口，无需 MongoDB），全部检查通过时退出码 0
.venv/bin/python -m inventory
# 等价的根目录入口
.venv/bin/python verify_inventory.py

# 40 个测试（38 passed + 2 个需真实 MongoDB 的集成测试在无服务时 skip）
.venv/bin/python -m pytest inventory/tests -o addopts="" -q
```

对真实 MongoDB（建议 5.0+，验收环境为 8.0）运行同一字节/等价合同：

```sh
# 直接跑测试（自动探测 INVENTORY_MONGO_URI，默认 mongodb://localhost:27017）
INVENTORY_MONGO_URI=mongodb://localhost:27017 \
  .venv/bin/python -m pytest inventory/tests/test_mongo_integration.py -o addopts="" -q

# 或用 CLI 播种并测量（--seed 写入 N 条带大字段商品）
.venv/bin/python -m inventory --mongo-uri mongodb://localhost:27017 \
  --db commerce --collection products --shop shop-bench --seed 100000
```

本机离线验收（20,000 条、每条 1 KiB 大字段）实测：二十次窄查询的
read+decoded 字节约为旧版整批读取的 **0.113**；20,000 条 × 2 KiB 时约 **0.061**。
数据量越大、正文字段越大，比值越接近“窄字段文档 / 全字段文档”的比值。

## 模块结构

| 文件 | 职责 |
| --- | --- |
| `contract.py` | `VersionToken`（版本令牌/签发句柄）、`InventorySnapshot`、`PagePreview`、`EstimateReport`、`ConsistencyStatus`、`EvidenceGap/EvidenceReason`、`OpBytes/ByteReport` |
| `errors.py` | `SnapshotVersionUnavailable`、`ConsistencyEvidenceUnavailable` 与驱动错误分类（`SnapshotTooOld`=246 等） |
| `spec.py` | `store_filter`、`stable_sort`（含 `_id` tiebreaker）、`display_projection`、`QuerySpec`、分页/计数 spec |
| `ports.py` | `ReadPort` 抽象与 `InMemoryReadPort`：MVCC 版本可见性、不稳定 tie 顺序模拟、真实 BSON 字节计量 |
| `mongo_port.py` | `PyMongoReadPort`：真实 PyMongo 同步适配器，snapshot session + 命令监听字节计量 + 版本捕获/重开钉版 |
| `service.py` | `InventoryService`：一起读、历史重开、估算看板的编排与证据校验 |
| `legacy.py` | 旧接入基线：无快照计数 + 单键排序分页 / 整批全字段读取，用于复现故障和字节对比 |
| `benchmark.py` | 二十窄查询 vs 旧整批的字节合同与同版全量逐项等价校验、目录播种 |
| `acceptance.py` / `__main__.py` / `verify_inventory.py` | 端到端验收场景与 CLI |
| `tests/` | 合同/回归/适配器接线/CLI/真实 Mongo 集成测试 |

## 编程接口

```python
from inventory import InMemoryReadPort, InventoryService, create_mongo_service

# 1) 真实 MongoDB：服务自带 snapshot 会话与命令监听
service = create_mongo_service(
    "mongodb://localhost:27017", database="commerce", collection="products",
    page_size=20, page_count=2,
)
snapshot = service.load_store_preview("shop-1")

if snapshot.evidence_missing:
    # 缺证：snapshot.evidence.reason ∈ snapshot_expired / snapshot_unsupported /
    # transport / version_mismatch；此时 total=None、pages=()，不得渲染半成品
    raise RuntimeError(snapshot.evidence.as_dict())
if snapshot.is_empty:
    # 真实空店：total == 0，version 是服务端返回的快照点证据
    ...
else:
    assert snapshot.total == 精确筛选总数
    for page in snapshot.pages:          # 前两页，顺序稳定、无重复
        render(page.items)
    handle = snapshot.issued_handle      # 交给调用方保存的“签发版”句柄

# 2) 历史预览按签发版重开（旧快照过期会抛 ConsistencyEvidenceUnavailable）
old_page = service.reopen_preview(handle, "shop-1", page=1, page_size=20)

# 3) 无筛选估算看板：宽松近似合同，不能当作某店的精确总数
estimate = service.estimate_catalog_total()
print(estimate.estimated_total, estimate.contract)
service.port.close()
```

离线/测试时把 `InMemoryReadPort(products)` 注入 `InventoryService(port)` 即可获得
完全相同的编排语义；内存读口按单调版本做 MVCC 可见性，并可用
`unstable_tie_order=True` + `tie_permuter` 确定性复现“同排序值导致第二页重复”。

## 一致性与证据如何落地

- **同一版本**：`PyMongoReadPort.open_snapshot()` 调用
  `MongoClient.start_session(snapshot=True)`。首个读命令只带
  `readConcern.level="snapshot"`，服务端选定快照并在回复中返回
  `atClusterTime`（count 在顶层、find 在 `cursor.atClusterTime`）；驱动
  `ClientSession._process_response` 捕获后，同一 session 的后续 count/find
  自动携带 `readConcern.atClusterTime`。适配器把该时间戳包装为
  `VersionToken(timestamp=Timestamp(...), origin="server-atClusterTime")`，
  服务还会逐页比对令牌，任何不一致都判为 `VERSION_MISMATCH` 缺证。
- **签发与重开**：`VersionToken.encode()` 生成 `invv1.<base64url>` 不透明句柄；
  `reopen_preview` 新建 snapshot session 并把令牌时间戳种入驱动的
  `_snapshot_time` 钉版路径，使首条命令即带 `atClusterTime`。快照历史过期
  （MongoDB `SnapshotTooOld`，code 246）或部署不支持快照（< 5.0）会被翻译为
  `EvidenceReason.SNAPSHOT_EXPIRED / SNAPSHOT_UNSUPPORTED`。
- **缺证 vs 真实零件**：一起读永不返回“混合结果”。任何端口/驱动失败都收敛为
  `InventorySnapshot(status=EVIDENCE_UNAVAILABLE, total=None, pages=(),
  evidence=EvidenceGap)`；健康端口上的零命中是 `status=EMPTY, total=0` 且带版本
  令牌。严格/重开 API 则抛 `ConsistencyEvidenceUnavailable(gap)`。
- **稳定分页**：所有预览 spec 使用 `[(sort_rank, ASCENDING), ("_id", ASCENDING)]`
  的全序排序 + `skip/limit`；`_id` 唯一，相等排序值的行序在任意独立查询/页间
  确定一致。
- **字节效率**：预览投影固定为 `_id/shop_id/title/sort_rank/price/status`，
  `body/description/rich_content/attributes_blob` 不下发。字节计量分两层：
  内存口用 `bson.encode` 精确计算命令与回复/文档字节；Mongo 口用
  `CommandListener` 从真实 `CommandStartedEvent.command` 与
  `CommandSucceededEvent.reply`（含 `firstBatch/nextBatch`，聚合 getMore）
  统计 BSON 字节。`run_byte_contract` 用 20 个共享同一版本的窄查询分页覆盖
  全量，并与同版全量投影查询逐字典比对，再与旧版单次无投影整批读取比较
  `response/decoded/read_and_decoded` 三个比值，任一 ≥ 0.2 即失败。

## 与仓库约定的关系

本包是仓库内新增的独立应用层读模型，不修改 `pymongo/`、`bson/` 等驱动代码，
因此不需要 `just synchro` 生成；同步 API 与本环境 `.feedback` 的 pytest  setup
一致。`pyproject.toml` 仅为新子树补充了 ruff per-file-ignores（CLI 的 `print`
与 `inventory/tests/` 的测试风格规则）。真实 Mongo 集成测试默认 skip，
不依赖本机服务即可运行全部离线测试。
