# outbox: 出件缓冲的诊断与恢复判据

按真实缓冲镜像和两端持久记录（append-only JSONL journal）重跑的诊断与恢复。
判据全部来自落账位置，不随 Python 异常类型猜测。

## 帧与账

- 帧格式：`seq(uint32) | length(uint32) | crc32(payload) | payload`，
  payload 为正常 pack（`msgpack.packb(..., use_bin_type=True)`，保序 map）。
- 发送方账：`packed(seq, offset, length, crc)` / `sent(upto)` /
  `short_write(upto)` / `pack_error(seq, committed)` / `write_error(upto)`。
- 接收方账：`rx_bytes(stream_upto)` / `applied(seq, offset)` /
  `dup_ignored(seq)` / `crc_error(seq, offset)`。
- `offset` 即原消费位置：逐件定位，支持只续某件或挂起待核。

## 打包污染 vs 短写

- **打包污染（pack pollution）**：账上最后错误是 `pack_error`，且缓冲镜像
  在 `committed`（最后一个已提交帧末尾）之后还有字节。尾巴是失败记录
  泄漏的半成品帧：截断到 `committed`，绝不发送。已提交前缀用
  `diagnose_buffer` 对拍（正常 pack + 保序 map + 只进输出重打包逐字节
  比对）；前缀也不符则是 `buffer_corrupt`，整缓冲隔离、按账重建。
  本实现的 `BufferedSender` 先包进临时缓冲、成功才提交，污染在结构上
  不会发生；判据用于核验外来/遗留缓冲。
- **短写（short write）**：账上最后错误是 `write_error` 或存在
  `short_write`。`sent(upto)` 是双方确认的已发前缀；接收方
  `stream_upto <= sent_upto` 且为其前缀。`upto` 不在帧边界上即
  `mid_frame=True`：有一件发了一半，该件整帧续传（接收方按帧界丢弃
  不完整尾帧）。

## 恢复判据（reconcile）

对每件记录，按两端持久记录判定，与发送方看到的报错类型无关：

- `done`：接收方账上有 `applied(seq)`。业务事实已存在，绝不重发——
  回执丢失也不重发（接收方对重复帧 `dup_ignored`，幂等兜底）。
- `pending_verify`：帧已完整到达接收方（`end <= rx_upto`）但无
  `applied` 账。待核：先查接收方持久记录（`resolve_pending`），
  确认已入账则并入 `done`，否则转入 `resume`。不许猜。
- `resume`：未确认完整送达。只续这些件（`RecordBuffer.frames_for`），
  结构上不存在整批重传（`RecoveryPlan.resends_whole_batch is False`）。

## 积压控制（多通道泵）

- 每通道独立有界积压：内存 `mem_limit` + 磁盘 spool `spool_limit`，
  双上限后 `submit` 背压返回 False，丢弃按序号区间精确落账
  （`drop_ranges` + journal `drop` 事件），恢复时按账补缺件。
- 失联通道退避期间来件进入有界延迟队列（不预先打包），避免失联方
  消耗健康方 CPU；恢复后批量补包再发。
- 单通道异常只影响自身（指数退避），健康通道吞吐 ≥ 单方 80%；
  诊断 + 积压控制新增峰值内存 ≤ 48 MiB。

## 复跑

```bash
python3 -m pytest test/test_outbox.py -q
```
