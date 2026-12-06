# 补货目录续页关联审计（回环 HTTP 替身）

用本机证据复现“两条采集线货号同字、接收线程丢失一条关联记录”的场景，并用 Parsel
实际解析 XML 索引与 HTML 表单来决定后继，诊断哪些续页漏取、哪一次开始错绑、哪条
接收记录能消除歧义。**不修改 parsel 库源码**，只使用其公开选择器 API。

## 运行

```bash
.venv/bin/python -m loopback_audit.self_check   # 断言式自检
.venv/bin/python -m loopback_audit.run_audit    # 完整见证与诊断输出
```

本机沙箱禁止 socket `bind`，所以替身不是 TCP 监听，而是进程内 urllib 回环传输
（`server.py` 的 `LoopbackHandler`）。请求行、HTTP 状态码、`Content-Type`、请求日志、
响应体指纹都与真实 HTTP 语义一致；采集器仍通过 `urllib.request` opener 取数。

## 文件

- `server.py`：回环替身。东/西入口各三行同字货号；东用 XML `<next href>`，西用 HTML
  `form.pager`；`west:17` 是空列表但带真实后继到 `18`，`18` 为终页。含请求日志与
  同页重发模式。
- `collector.py`：Parsel 采集器。后继只来自解析结果（XML `//next/@href`；HTML
  `form.pager` action + `input[name=cursor]`），记录请求/接收时间、响应摘要与 sha1；
  共享缓存只在显式 `allow_shared` 时命中且不产生新请求。
- `evidence.py`：证据模型、相容对照表（请求表达与解析表达都相同才允许共享）、时间窗/
  签收约束、解释枚举、缺页分类与“按 cursor 字面绑定”反例。
- `run_audit.py`：场景 A（混合请求 + 一条丢失关联）与场景 B（确认/重发同形批次）。
- `self_check.py`：关键不变量断言。

## 结论映射

- **肯定缺页（所有解释）**：`west:18`。西区 17 的真实后继从未被请求，空页也带后继。
- **仅部分（不可能的）解释里缺**：`east:17`。歧义 token 若错绑到 `west:17`，东区独有
  的晚回执无请求可产，该解释即不可能。
- **错绑起点**：把 `cursor=17` 当字面键，让 `west:17` 的 HTML 空页响应跨区覆盖
  `east:17` 的 XML 页；相容对照表因请求表达不同直接拒绝。
- **可补的确切接收记录**：替身服务端请求日志中丢失 token 的真实路径
  `GET /east/page?cursor=17`（含 XML 响应指纹），注入后歧义收敛为唯一一致解释。

## 见证编号

W1 Parsel 实测后继；W2 空页仍带后继；W3 服务端请求日志（确切来源）；W4 重发指纹一致；
W5 相容对照表；W6 共享命中不产生新请求；W7 服务端同页重发记录。
