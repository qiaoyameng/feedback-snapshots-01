# CloudEvents v0.3 → v1 迁移台账（Migration Ledger）

本目录配套的实现位于 `src/cloudevents/migration/`，在不修改上游 SDK 默认行为的前提下，
提供一套可双接收、可撤回、可历史复核、可崩溃恢复、可增量补证的迁移台账。

## 背景与根因

上游 SDK 的两个事件工厂（`cloudevents.core.v03.event.CloudEvent` 与
`cloudevents.core.v1.event.CloudEvent`）在消息缺少 `time` 时会注入
`datetime.now(timezone.utc)`。历史 v0.3 来件没有显式业务时间时，解码后的
`get_time()` 拿到的是**解码当下**的时钟，重新序列化后会把“今天”写成原始时间证据，
导致：

- 无业务时刻的历史消息被记到新日期；
- HTTP/Kafka 两个副本的原始非零偏移在合并时被归一化或丢失；
- 晚到的、带签发凭据的时间补证与同身份重复投递冲突，被当成重复事件丢弃；
- 撤回新版入口后，旧路径再次用 `now()` 给无时间来件落账；
- 崩溃窗口“新版已接受、旧入口未见结果”后，两边状态无法与独立重放对齐。

台账在**进入 SDK 构造之前**直接从原始传输载体提取时间令牌（HTTP `ce-time` 头 /
Kafka `ce_time` 头 / 结构化 JSON 的 `time` 字段），把“原始时间证据”作为独立事实保存；
SDK 注入的 `now` 在证据缺失时会从事件属性中移除，保证回读/再序列化忠实于原件。

## 模块结构

- `time_evidence.py`：时间证据模型。`WireTime` 保留原始令牌、UTC 绝对时刻、原始偏移分钟；
  `TimeFact` 读模型区分 `status`（`proven` / `pending` / `supplemented`）、
  `provable_time`（可证时刻，UTC）、`original_offset_minutes`（原偏移）、
  `business_date`（业务日期）以及每个绑定副本的偏移。
- `signing.py`：HMAC-SHA256 签发凭据。`IssuerKey` / `IssuerRegistry` / `TimeSupplement`
  对规范化 JSON 签名并严格验签；未知签发方、错钥、篡改一律拒绝且不改变 `pending` 状态。
- `wire.py`：中性 `WireMessage` 与真实绑定适配（核心 `HTTPMessage`/`KafkaMessage`、
  公共 `cloudevents.v1.http` / `cloudevents.v1.kafka`），含原始时间提取、
  投递指纹、证据保留解码与 v0.3 投影（`dataschema`→`schemaurl`，缺时间不补 `now`）。
- `store.py`：SQLite 持久化（标准库），表 `events / observations / time_evidence /
  outbox / entry_mode / audit`，带身份、状态索引；线程局部连接 + 串行写事务；
  `ReadMeter` 计量持久读取行数与字节数。
- `legacy.py`：旧版 v0.3 入口台账（独立 SQLite），幂等应用 v0.3 投影，
  并可按原版本经 v0.3 工厂回读已签发材料。
- `gateway.py`：`MigrationGateway`（别名 `MigrationService` / `MigrationLedger`）。
  负责双接收、模式切换（`dual` / `legacy-v03` / `v1-only`）、补证、outbox 派发与
  `recover()` 重放、`read_back()` 双绑定回读、`CrashHook` 故障注入。
- `review.py`：`HistoricalReview` 全量重算 vs 按键增量刷新，输出读取量与比率。
- `replay.py`：不经过台账存储的独立重放预言机 `independent_replay` 与
  `compare_gateway_to_replay` 一致性比对。
- `scenario.py`：种子确定性的混合批次生成器，全部经真实 HTTP/Kafka 编码器产生，
  覆盖两版本、两绑定、binary/structured、非零偏移、无时间消息、跨绑定副本与精确重复。
- `drill.py`：十万条/并发混合批次与崩溃/撤回/补证/读放大的本地演练 CLI。
- `service.py`：`MigrationService` 兼容门面与 `migrate_wires()` 便捷函数。

## 关键语义

- **身份**：CloudEvents 身份为 `(source, id)`，台账键 `f"{source}#{id}"`。
- **投递幂等**：`WireMessage.fingerprint()` 对绑定、归一化头、体、Kafka key 做
  SHA-256；同一精确投递重放返回 `duplicate-delivery`，不新增事件/证据。
- **副本合并**：同一身份经 HTTP 与 Kafka 的不同表示各存一条 `observation`；
  时间证据按修订号追加；偏移逐副本保留（`binding_offsets()`），主原偏移取最早的
  原始时间令牌。同一绝对时刻不同偏移不会被误判为冲突。
- **补证不是重复**：`submit_supplement(TimeSupplement)` 走独立的 `time_evidence`
  修订链；验签通过后状态转 `supplemented`，业务日期取补证凭据断言日期或按补证时间
  偏移计算；事件数与观测数不变。
- **业务日期**：有原始时间时按**原始偏移**对应的日历日计算（如
  `2026-12-09T00:30:00+08:00` 的 UTC 是 `2026-12-08`，业务日期为 `2026-12-09`）；
  无时间且无有效补证时为 `None`（`pending`），绝不使用处理当天。
- **双写与崩溃窗口**：`receive()` 在一个事务内提交事件、观测、原始证据与 outbox
  （新版入口已接受点）；提交后才向独立旧台账派发并把 outbox 标记 `PROCESSED`。
  `CrashHook` 在 `after_new_accepted` 点可抛 `InjectedCrash` 或 `os._exit(7)`。
  重开后 `recover()` 幂等重放 `PENDING` outbox（旧台账按主键 `ON CONFLICT DO NOTHING`）。
- **撤回**：`withdraw_new_entry()` 先 `recover()` 排空 outbox，再把持久模式置为
  `legacy-v03`；该模式只接收 `0.3`，v1 来件抛 `EntryWithdrawnError`；模式跨重启保留。
  切换模式不重写任何时间证据。`restore_new_entry()` 恢复双接收。
- **读放大**：补证后 `HistoricalReview.amplification(keys)` 比较增量点查与全量扫描的
  `ReadUsage`；验收阈值 `incremental_bytes <= 0.1 * full_bytes`。

## 用法示例

```python
from cloudevents.migration import MigrationGateway, IssuerKey, TimeSupplement

key = IssuerKey.from_secret_text("gsb-time-authority", "key-2026-12", "secret")
gateway = MigrationGateway("migration.sqlite3", registry=IssuerRegistry([key]))

# 真实 SDK HTTPMessage / KafkaMessage 直接接入
result = gateway.receive_http(http_message)
fact = gateway.get_time_fact(result.event_key)
print(fact.status, fact.provable_time, fact.original_offset_minutes, fact.business_date)

# 同一身份经两种绑定回读
view = gateway.read_back("/svc/orders", "evt-1")
for read in view.reads:
    print(read.binding, read.offset_minutes, read.event.get_id())

# 晚到的签发补证
supplement = TimeSupplement(
    event_source="/archive/no-time", event_id="evt-9",
    time="2026-12-09T20:30:00+08:00", issuer=key.issuer, key_id=key.key_id,
    business_date="2026-12-09",
).sign_with(key)
gateway.submit_supplement(supplement)

# 撤回新版入口 / 恢复 / 崩溃恢复
gateway.withdraw_new_entry()
gateway.restore_new_entry()
gateway.recover()
```

## 本地十万条演练（已实际运行）

```sh
.venv/bin/python -m cloudevents.migration.drill run --events 100000 \
    --workers 8 --concurrent-events 10000 --supplement-count 50
```

最近一次在本机（macOS，Python 3.12，SQLite，最终交付代码）的结果（完整报告随仓库保存于
`MIGRATION_DRILL_REPORT.json`，运行目录 `$TMPDIR/drill-100k-verified/`）：

- 混合批次 103,000 条投递 = 100,000 个唯一身份 + 1,000 个跨绑定副本 + 2,000 精确重复；
  版本/绑定/模式约各半，偏移含 `+08:00/+05:30/-05:00/+09:00/+02:00/Z`；
  其中 15,061 个身份无显式业务时间，全部保持 `pending`。
- 8 线程并发收件 77.9s（约 1,322 条/s，含逐消息持久化与旧台账派发）；
  另起 16 线程 10,400 条并发批次 7.2s（约 1,438 条/s）。
- 补证读量：全量重算读取 302,050 行 / 82,785,796 字节；50 条补证增量读取
  300 行 / 83,090 字节，字节比率 **0.00100**、行比率 0.00099（远低于 0.1 上限）。
- 崩溃演练（20,000 批次，第 5,000 条新入口提交后、旧入口派发前 `os._exit(7)`，
  标记文件记录 hits=5000）：重开后 `recover()` 恰好补放 1 条缺口；全量重投后
  21,400 条中 5,400 条幂等跳过；最终 20,000 身份、21,000 观测、outbox 全处理、
  旧台账 20,000，与独立重放 **0 处不一致**。
- 撤回演练（第 2,000 条注入崩溃后 `withdraw_new_entry`）：排空 outbox
  （含 1 条跨绑定副本的幂等 duplicate）；前 2,000 条投递（1,000 身份×两绑定）
  与独立重放一致；撤回后新到 3 条 v0.3 无时间来件全部 `pending`、业务日期为空、
  回读事件 `time is None`、未记到当天 `2026-12-09`；10 条有效补证落到 `2026-11-30`/
  `2026-12-09` 业务日期；伪造签名被拒；最终与含补证的独立重放 0 处不一致。

复现：`scripts/run_migration_drill.sh 100000`（或直接运行上面的
`python -m cloudevents.migration.drill run` 命令；小规模自检可用
`pytest tests/test_migration/test_drill_e2e.py`）。

## 测试

```sh
.venv/bin/python -m pytest -q -o addopts= tests/test_migration/
```

`tests/test_migration/` 共 34 个用例，覆盖偏移保留与双绑定往返、SDK `now` 默认值
根因对照、v0.3 原版本回读、公共 HTTP/Kafka 适配、副本合并与重复幂等、签名补证与
篡改拒绝、进程内/真实子进程崩溃恢复、撤回与模式持久化、读放大阈值和端到端演练。
仓库全量（剔除缺少可选 `sanic` 依赖的 3 个既有收集错误模块）为 764 passed / 18 xfailed，
上游基线命令 125 passed。
