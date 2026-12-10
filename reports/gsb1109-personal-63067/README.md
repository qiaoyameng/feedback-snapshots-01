# GSB1109-PERSONAL-63067 邮箱采集「0 的三种来处」排查与恢复台账

本目录由 `examples/gsb1109_personal_63067/run_audit_recovery.rb` 生成，可随时重跑核对：

```sh
ruby examples/gsb1109_personal_63067/run_audit_recovery.rb
```

## 产物

- `排查结果.md` — 三箱实际范围、请求、回执、关联判定与未确认邮件的逐项对应。
- `恢复结果.md` — 实际补取请求、归档、最终对账与全部断言结果。
- `recorded-trace.json` — 按题面重建的历史请求/回执记录（审计输入）。
- `ledger-audit.json` — 审计台账（机器可读）。
- `ledger-recovery.json` — 恢复计划、执行结果与二次规划（机器可读）。
- `checks.json` — 可核对断言清单与实际观测。
- `archive/` — 持久归档：`/<邮箱 slug>/<序位>.message` 为原始邮件字节，`<序位>.json` 为 sha256/UID/来源 sidecar；其中 1、2 号为历史已归档，3–6（乙）与 3–5（丙）为本轮恢复新归档。

## 结论速览

- 第一箱 `Collect/第一箱-完整搜索为空`：完整 `SEARCH` 零匹配，且非分页 `FETCH 1:*` 无响应、`EXISTS=0`，**从记录结清为真空箱**。
- 第二箱 `Collect/第二箱-分页空页与错配`：固定 2 序位分页；`3:4` 当前页空但 `COUNT=6` 表明后续有 `5:6`；另有一轮返回覆盖 `3:4` 的错配空页，已保留其对 `B-P2/3:4` 的原关联，当前 `5:6` 待核；共享连接切到丙箱后冲刷的 B 旧页（UID 101/102）按原作用域路由，不并入丙箱。恢复按 B 自己的分页表示补取 `3:4`、`5:6` 并归档。
- 第三箱 `Collect/第三箱-只声明总量`：首轮只声明总数 5，序位 1–2（UID 201/202）已真交归档，服务端确认剩余 `3:5`；审计将其判为「只声明总量」，恢复按 C 的尾区间表示补取 `3:5` 并归档。
- 已持久归档的 1、2 号不重读；恢复后重新规划动作数为 0。

## 库 API（`Net::IMAP::MailboxCollect`，随 `require "net/imap"` 加载）

- `Net::IMAP::MailboxCollect::Trace.build { |t| t.request/page/count/switch/... }`：记录可序列化的请求/回执台账。
- `Net::IMAP::MailboxCollect::Auditor.new(trace, archive:).audit` → `AuditResult`（每箱 `MailboxAudit`：findings、coverage、mismatched_pages、foreign_arrivals、unconfirmed_positions、settlement）。
- `Net::IMAP::MailboxCollect::ArchiveStore.new(root:)`：文件/内存持久归档，`confirmed?` / `confirmed_positions` / `confirm_message!`。
- `Net::IMAP::MailboxCollect::RecoveryPlanner.new(audit, archive:).plan` → `RecoveryPlan`（只含未被正确页面覆盖且未持久归档的位置，COUNT 不作覆盖证据）。
- `Net::IMAP::MailboxCollect::RecoveryRunner.new(connection, archive:).run(plan)`：驱动 `#select`/`#fetch` 连接；内置 `ScriptedConnection` 离线脚本服务器，`NetIMAPAdapter` 适配真实 `Net::IMAP` 客户端。
- 零来源常量：`ZERO_COMPLETE_SEARCH_EMPTY`、`ZERO_NONPAGED_FETCH_EMPTY`、`ZERO_PAGED_EMPTY_REMAINING`、`ZERO_COUNT_ONLY`、`ZERO_MISMATCHED_PAGE`。
- 兼容别名：`Net::IMAP::Collection`、`Net::IMAP::MailboxCollector`（facade）。

## 核对通过情况

全部 29 项断言通过。
