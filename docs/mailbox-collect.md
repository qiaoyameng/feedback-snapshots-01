# Mailbox Collect — 分页采集对账与恢复（GSB1109-PERSONAL-63067）

`Net::IMAP::MailboxCollect` 是 `net-imap` 之上的邮箱采集对账层，用来区分采集界面上
数字 `0` 的三种来源，并在不重做已归档邮件的前提下完成准确补取。它不替换
`Net::IMAP` 客户端：真实连接通过 `Net::IMAP::MailboxCollect::NetIMAPAdapter`
接入，离线核对使用内置的 `ScriptedConnection`。

## 三种「0」

| 常量 | 含义 | 结账方式 |
| --- | --- | --- |
| `ZERO_COMPLETE_SEARCH_EMPTY` | 完整搜索（非分页、全条件）回执无任何结果 | 记录可结清为真匹配为空 |
| `ZERO_NONPAGED_FETCH_EMPTY` | 既有非分页取数（如 `FETCH 1:*`）无响应，与 `EXISTS=0` 互证 | 确认真空箱 |
| `ZERO_PAGED_EMPTY_REMAINING` | 分页当前页为空，但 COUNT/STATUS 回执登记的序位超出本页 | 仅本页为零，范围待核 |
| `ZERO_COUNT_ONLY` | 只声明总量 COUNT，候选序位未逐个核实 | 按服务器登记序位枚举补取 |
| `ZERO_MISMATCHED_PAGE` | 返回空页的实际覆盖与当前请求范围不符 | 保留原关联，当前页待核 |

## 核心规则

- **范围按服务器登记的结果序位**：分页区间是服务器结果序位（选中邮箱的消息序号，
  或搜索结果的登记顺序），不是客户端自造的页号。
- **关联不迁移**：每个页面按 tag/请求 ID 关联到发出它的请求，并校验内容覆盖区间；
  错配空页同时保留「在线请求关联」和「实际范围/原请求关联」，绝不用于结清当前页。
- **作用域隔离**：台账按邮箱（及连接/选择上下文）分账。两箱共享一条连接并先后
  `SELECT` 换箱时，旧响应即使序位号重合（如都是 `1:2`），也按原始邮箱/纪元路由，
  不并入新箱覆盖；跨作用域到达会记录到新箱的 `foreign_arrivals` 与原箱的
  `cross_scope_routed`。
- **COUNT 不是覆盖证据**：`EXISTS`/`STATUS MESSAGES` 只确定登记总量与候选宇宙；
  计划中的待取位置 = 登记范围 − 正确关联页面已覆盖位置 − 持久归档已确认位置。
  有界空页与错配空页都不算覆盖。
- **归档不重读**：`ArchiveStore`（内存或文件 sidecar + 原始字节 + sha256）持久确认
  过的号在规划阶段即被剔除，恢复请求的 sequence-set 中不会出现它们。
- **恢复校验**：runner 对每页校验返回序号属于请求集合；空页或越界页记录异常并重试，
  仍失败则进入 `unresolved_actions`，不标记已解决。

## 典型用法

```ruby
require "net/imap"

trace = Net::IMAP::MailboxCollect::Trace.build do |t|
  t.query_spec(mailbox: "INBOX", kind: :sequence_fetch, page_size: 2,
               pagination: :fixed_pages, attributes: ["UID", "BODY.PEEK[]"])
  t.count(mailbox: "INBOX", exists: 5, source: :select)
  t.request(mailbox: "INBOX", request_id: "p1", tag: "A001",
            command: "FETCH 1:2", set: "1:2", ordinal_range: 1..2)
  t.page(mailbox: "INBOX", request_id: "p1", tag: "A001",
         covered_range: 1..2, items: [message1, message2])
  t.count(mailbox: "INBOX", exists: 5, source: :status, confirmed_remaining: 3..5)
end

archive = Net::IMAP::MailboxCollect::ArchiveStore.new(root: "var/archive")
audit   = Net::IMAP::MailboxCollect.audit(trace, archive: archive)
plan    = Net::IMAP::MailboxCollect.plan(audit, archive: archive)

imap = Net::IMAP.new("imap.example.com")
imap.authenticate("LOGIN", "user", "secret")
connection = Net::IMAP::MailboxCollect::NetIMAPAdapter.new(imap)
result = Net::IMAP::MailboxCollect.recover(plan, connection, archive: archive)
result.success? #=> true
```

## 本题的可核对执行

- 场景脚本（重建三箱记录、执行审计与恢复、写出台账与报告、运行 29 项断言）：
  `examples/gsb1109_personal_63067/run_audit_recovery.rb`
- 报告与台账：`reports/gsb1109-personal-63067/`
  - `排查结果.md` / `恢复结果.md`
  - `recorded-trace.json` / `ledger-audit.json` / `ledger-recovery.json` / `checks.json`
  - `archive/<邮箱 slug>/<序位>.message` 与 `<序位>.json`
- 单元测试：`test/net/imap/test_mailbox_collect.rb`（14 个用例、67 项断言，纯进程内
  假连接，不需要网络或本地端口）。

```sh
ruby examples/gsb1109_personal_63067/run_audit_recovery.rb   # 退出码 0 表示 29/29 通过
ruby -Ilib test/net/imap/test_mailbox_collect.rb              # 14 tests / 67 assertions
```

## 题面场景的对账结果

- 第一箱 `Collect/第一箱-完整搜索为空`：完整 `SEARCH` 零匹配 + 非分页 `FETCH 1:*`
  无响应 + `EXISTS=0` → `closed_confirmed_empty`，从记录结清，不发补取。
- 第二箱 `Collect/第二箱-分页空页与错配`：`COUNT=6`；`1:2`（UID 101/102）已交付归档；
  `3:4` 当页空；`B-P3` 请求 `5:6` 却收到覆盖 `3:4` 的错配空页，原关联保留到 `B-P2`；
  换箱后到达的 B 旧页（UID 101/102 与旧空页）路由回 B。恢复按固定 2 序位表示补取
  `3:4`、`5:6`。
- 第三箱 `Collect/第三箱-只声明总量`：`COUNT=5`；`1:2`（UID 201/202）已真交归档；
  服务端确认剩余 `3:5`。恢复按尾区间表示补取 `3:5`。
- 恢复只新发 3 个 FETCH（`3:4`、`5:6`、`3:5`），新归档 7 封；再次规划动作数为 0。
