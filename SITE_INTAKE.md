# 站点双通道 CloudEvents 接件与签发对账（GSB1109-PERSONAL-62933）

本目录在 CloudEvents Python SDK（`cloudevents`，editable 安装于 `src/`）之上，实现题面要求的
HTTP / AMQP 两条真实 CloudEvents 通道的接件、证据分层、外部签发回执校验、授权时间窗裁决、
正式等价合件、断通道恢复补传、幂等去重、性能隔离与回执台账独立重开。

## 一键验收

```sh
# 使用题目锁定的虚拟环境（见 .feedback/README.md）
.venv/bin/python verify.py
# 或
.venv/bin/python -m siteintake.acceptance
```

`verify.py` 会：

1. 启动**真实的外部签发回执 HTTP 服务**（`127.0.0.1` 随机端口，提供签名回执查询与授权解析）；
2. 启动**真实 HTTP CloudEvents 接入服务**（`http.server.ThreadingHTTPServer` + SDK
   `cloudevents.core.bindings.http` 二进制绑定）；
3. 启动 **AMQP 通道**：生产者经 SDK `cloudevents.core.bindings.amqp` 把事件编码为
   `AMQPMessage`（`cloudEvents_` 应用属性 + content-type + JSON data），通过真实 TCP 环回
   帧传输到接入端，再由 SDK AMQP 绑定解码；
4. 顺序执行 A–I 九组验收检查，全部通过时退出码为 `0`，并写出 `acceptance-report.json`
   （默认状态目录 `.siteintake-state/`，含两条通道的哈希链回执台账与签发密钥演示文件）。

常用参数：

```sh
.venv/bin/python verify.py --perf-n 100000      # 混发总量（默认 100000）
.venv/bin/python verify.py --no-perf            # 跳过十万条性能门禁
.venv/bin/python verify.py --temp-state         # 状态目录用临时目录
.venv/bin/python verify.py --output /tmp/r.json
```

也可以用 pytest 运行同一套验收（含快速单元测试）：

```sh
.venv/bin/python -m pytest tests/test_siteintake_acceptance.py -q
# 仅跑不绑定端口的快速测试：
.venv/bin/python -m pytest tests/test_siteintake_acceptance.py -q -k "not full_acceptance"
```

## 题面条款与验收检查对照

| 题面要求 | 检查 | 落点 |
| --- | --- | --- |
| 两个真实绑定往返消息 + 外部签发回执，可查原通道/实际发送站点/业务来源/适用授权 | `A_two_real_binding_roundtrips_and_receipts` | `scenario.py` 中 E1(HTTP)/E2(AMQP)，经回执服务 HTTP 取回执并验签；`store.lookup()` 返回四维证据 |
| 只有经正式确认等价的证据才合件 | `B_merge_only_on_formal_equivalence` + A 中的 `EQ-FACT-1001` | `receipts.Equivalence` 签名回执 + `pipeline._apply_equivalence`；无等价回执的同事实双消息保持两个案件 |
| 当天授权范围切换，早先签发消息仍到达 | `C_authorization_switch_late_old_messages` | 授权窗口按**消息签发时间** `issued_at` 裁决（半开区间），`FixedClock` 固定在切换日中午；旧件命中 `AUTH-*-OLD`，切换后新件命中 `AUTH-*-NEW`，仅旧窗口的来源在切换后被拒 |
| 有效站点数据被同名运输属性覆盖 | `D_same_name_transport_attribute_overwrite` | 20 条 AMQP 消息中载荷 `site=ST-NORTH-01`、运输标记属性 `site/transport_site=ST-SOUTH-02`；分层保留后按回执归 NORTH（0 例串站），朴素“拍平 + 后写覆盖”参考实现 20 例全部错配 |
| 无权数据覆盖有效签发 | `E_unauthorized_data_cannot_overwrite_valid_issuance` | 无适用授权、引用不存在回执、HMAC 伪造回执一律进入隔离区，绝不修改已交付案件（`FACT-SEC-1` 始终 500） |
| 断任一通道后另一通道继续；恢复后同时补传更正旧件；无重复量、无串站 | `F_channel_cutover_recovery_corrected_backfill` | `HttpChannelRuntime.stop/start`、`AmqpChannelRuntime.stop/start` 模拟断链；`ReliableChannelSender` 外箱缓存并重放；恢复时刷新外箱与更正件线程并发；同 `(channel, ce-id)` 幂等；更正以新版本替换数量（100→120、200→260），重传不增修订 |
| 十万条混发、单通道短时积压时，持续可用通道同机 p95 接件延迟 ≤ 单独畅通时 2 倍 | `H_100k_mixed_load_p95_isolation` | `performance.py`：各通道独立 `Queue` + 独立 worker；混合相先暂停 AMQP worker 制造 49999 积压，测量 HTTP 从入队到提交的 p95，与同 50k 的 HTTP 单跑相比较 |
| 两边历史签发回执可独立重开 | `I_channel_receipt_journals_independently_reopenable` | `ReceiptJournal` 为每通道独立 JSONL 哈希链；进程内 `ReceiptJournal.open()` 校验序号/链/签名，并另起 `python -m siteintake.receipts reopen` 全新进程核验两本台账 |
| 最终交付无重复量、无串站 | `G_delivery_ledger_no_duplicates_no_cross_site` | 与脚本独立预算的台账逐项断言：50 案件 / 53 证据 / 3 隔离 / 52 修订 / 总量 2578，按裁决站点 `NORTH=1501、SOUTH=1077`，每案归属等于其主证据回执站点 |

## 核心设计

**三层站点身份，永不拍平同名属性。** 每条消息保存为 `EvidenceRecord`：

- `ce_source` / `declared_site`：SDK 解析 CloudEvents 信封后显示的来源（可能被复制或互换，不可信）；
- `payload_site`：事件数据内同名 `site` 字段；
- `transport_site`：通道层运输标记——HTTP 的 `X-Transport-Site`（及 `Site`/`transport-site` 别名），
  AMQP 的非 `cloudEvents_` 前缀应用属性 `transport_site` / `site`；
- `canonical_site`：由外部签发的授权回执按 `(business_source, 签发时间)` 裁决出的正式站点。

`provenance_conflict` 表示运输标记与回执裁决不一致（D 批的覆盖陷阱）；
`display_conflict` 表示信封/载荷显示站点与回执裁决不一致（A 批的互换陷阱）。
原始标记与全部字段始终保留，查询接口可同时给出“原通道、实际发送站点、业务来源、适用授权”。

**外部签发回执。** `ReceiptAuthority` 用 HMAC-SHA256 对规范化 JSON（排序键、紧凑分隔）签名，
回执类型包括 `authorization`（站点×业务来源×窗口×通道）、`source_association`（两来源正式签发关联）、
`equivalence`（针对具体事实、列出双方证据 id 与 attested_qty、指定主证据）、
`correction`（指向目标案件的更正数量）。接入端只接受验签通过、窗口覆盖签发时刻的回执。
验收中回执由真实 HTTP 服务提供（`HttpReceiptProvider`），十万条压测使用同一权威的本地目录与验签缓存路径。

**合件与计量。** 没有签名等价回执的消息一律按证据各自立案件；存在等价回执时汇入
`EQ.case_key` 指向的案件，数量只取回执指定的主证据当前值，等价成员只贡献证据链，
因此双通道重复送达不会把数量相加。更正回执产生新修订并替换案件当前数量；
同一 `(channel, CloudEvents id)` 的重传在提交点幂等去重。

**通道隔离与故障恢复。** `IntakeSystem` 为 HTTP/AMQP 各维护一个无界 `queue.Queue`
与一个守护 worker，提交存储的锁只覆盖短暂临界区；回执验签、JSON 解析均在 worker 内完成，
一个通道的积压/慢处理不会阻塞另一通道。通道运行时可 `stop()`（关闭监听套接字）/`start()`
（重新绑定随机端口）；生产者每次发送都动态读取当前地址，断链异常被 `ReliableChannelSender`
捕获并放入外箱，恢复后原样重放（相同 CE id，天然幂等）。

**回执台账。** `state_dir/journals/receipts-http.jsonl` 与 `receipts-amqp.jsonl`
是各自独立的哈希链 JSONL：每条记录含 `seq / prev_hash / receipt / entry_hash`，
重开时重算链哈希并逐条验签；`python -m siteintake.receipts reopen --path ... --secret-file ...`
可在新进程中独立重开任意一本。权威自身的签发流水另存 `authority-receipts.jsonl`。

## 模块地图

- `siteintake/receipts.py`：规范 JSON、HMAC 签名/验签、`ReceiptAuthority`、哈希链 `ReceiptJournal` 与重开 CLI。
- `siteintake/clock.py`：可注入时钟与 ISO-8601 解析（验收固定在切换日）。
- `siteintake/model.py`：`WireItem`、`EvidenceRecord`、`CaseRecord`、`QuarantineEntry`、决策与原因枚举。
- `siteintake/store.py`：线程安全交付存储、幂等证据索引、等价合件、版本更正、台账汇总与查询。
- `siteintake/pipeline.py`：每通道队列/worker、绑定解码、分层提取、授权与回执裁决、合件/更正/隔离。
- `siteintake/authority_service.py`：外部回执 HTTP 服务与 HTTP/本地两种 `ReceiptProvider`。
- `siteintake/transports/`：HTTP 运行时与生产者（SDK HTTP 绑定 + 真实 socket）、
  AMQP TCP 帧环回运行时与生产者（SDK AMQP 绑定）、帧编解码、外箱与规格。
- `siteintake/events.py`：确定性 CloudEvents/读数构造器。
- `siteintake/performance.py`：十万条混发隔离基准与 p95 比值门禁。
- `siteintake/scenario.py`：A–I 场景编排与全部断言。
- `siteintake/acceptance.py` / `verify.py`：报告生成、控制台摘要与进程入口。
- `tests/test_siteintake_acceptance.py`：快速单元测试与完整真实绑定验收测试。

## 本地验证记录

在编写代理的命令沙箱内，TCP `bind` 被seatbelt策略禁止，因此开发期用 `socketpair`
连接替换仅有的 TCP 监听层，其余（真实 `http.client` 请求栈、真实帧套接字、两个 SDK 绑定
编解码、真实回执 HTTP 语义、完整 `ScenarioRunner` 断言、子进程台账重开）全部保持不变，
以 `perf_n=100000` 跑通 A–I 全部检查（实测接件 p95 比值约 0.96–1.31，门禁上限 2.0；
AMQP 积压峰值 49999；两本台账分别 6/5 条回执且全新进程验链通过）。
在正常环境直接运行 `.venv/bin/python verify.py` 即使用真实 TCP 回环生成
`acceptance-report.json`；快速测试 5 项与上游基线 176 项在同一虚拟环境中均通过。
