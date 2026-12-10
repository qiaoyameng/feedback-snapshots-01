# frozen_string_literal: true

# GSB1109-PERSONAL-63067 — 邮箱采集界面「0 的三种来处」排查与恢复的可核对执行脚本。
#
# 运行（在仓库根目录）：
#   ruby examples/gsb1109_personal_63067/run_audit_recovery.rb
#
# 脚本做四件事：
#   1. 按题面重建三箱的历史请求/回执记录（含错配空页、共享连接换箱后的旧页重合）；
#   2. 用 Net::IMAP::MailboxCollect::Auditor 对账，产出排查台账与《排查结果.md》；
#   3. 用持久归档 + 脚本化 IMAP 连接执行精确补取，产出恢复台账与《恢复结果.md》；
#   4. 运行全部核对断言并写 checks.json；任一断言失败则以非零状态退出。

$LOAD_PATH.unshift(File.expand_path("../../lib", __dir__))

require "net/imap"
require "json"
require "fileutils"
require "time"

MC = Net::IMAP::MailboxCollect
ROOT = File.expand_path("../..", __dir__)
REPORT_DIR = File.join(ROOT, "reports", "gsb1109-personal-63067")
ARCHIVE_ROOT = File.join(REPORT_DIR, "archive")

BOX_A = "Collect/第一箱-完整搜索为空"
BOX_B = "Collect/第二箱-分页空页与错配"
BOX_C = "Collect/第三箱-只声明总量"
CONN_A = "conn-a"
SHARED = "conn-shared-1"
FETCH_ATTRS = ["UID", "RFC822.SIZE", "BODY.PEEK[]"].freeze

def message_bytes(uid, position, subject)
  <<~EMAIL
    From: collector@gsb63067.example
    To: archive@gsb63067.example
    Subject: #{subject}
    Message-ID: <gsb63067-#{uid}@gsb63067.example>
    X-GSB-Task: GSB1109-PERSONAL-63067
    X-Ordinal-Position: #{position}
    X-Registered-UID: #{uid}

    题面场景邮件：#{subject}。
    服务器登记结果序位 = #{position}，IMAP UID = #{uid}。
    本字节串同时作为持久归档附件的原始内容用于 sha256 核对。
  EMAIL
end

def build_message(position, uid, subject)
  body = message_bytes(uid, position, subject)
  MC::Message.new(
    position: position, seqno: position, uid: uid, subject: subject,
    size: body.bytesize, sha256: MC::RangeSupport.sha256_hex(body), body: body
  )
end

B_MESSAGES = {
  1 => build_message(1, 101, "乙箱序位1-采购报价单"),
  2 => build_message(2, 102, "乙箱序位2-供应商合同"),
  3 => build_message(3, 103, "乙箱序位3-入库单"),
  4 => build_message(4, 104, "乙箱序位4-质检记录"),
  5 => build_message(5, 105, "乙箱序位5-物流回执"),
  6 => build_message(6, 106, "乙箱序位6-发票附件")
}.freeze

C_MESSAGES = {
  1 => build_message(1, 201, "丙箱序位1-增值税发票"),
  2 => build_message(2, 202, "丙箱序位2-银行对账单"),
  3 => build_message(3, 203, "丙箱序位3-报销单"),
  4 => build_message(4, 204, "丙箱序位4-合同扫描件"),
  5 => build_message(5, 205, "丙箱序位5-签收凭证")
}.freeze

def build_trace
  MC::Trace.build(source: "GSB1109-PERSONAL-63067 采集界面历史记录（按题面重建的请求/回执台账）") do |trace|
    trace.query_spec(mailbox: BOX_A, kind: :search,
                     criteria: ["FROM", "nobody@example.invalid"],
                     pagination: :complete, attributes: ["UID"])
    trace.query_spec(mailbox: BOX_B, kind: :sequence_fetch, page_size: 2,
                     pagination: :fixed_pages, attributes: FETCH_ATTRS)
    trace.query_spec(mailbox: BOX_C, kind: :sequence_fetch, page_size: 2,
                     pagination: :tail_window, attributes: FETCH_ATTRS)

    # ---------- 第一箱：完整搜索零匹配 + 非分页 FETCH 佐证 + COUNT 0 ----------
    trace.count(mailbox: BOX_A, conn: CONN_A, exists: 0, tag: "A-SEL", source: :select,
                note: "SELECT 回执 * 0 EXISTS")
    trace.request(mailbox: BOX_A, conn: CONN_A, request_id: "A-SEARCH", tag: "A001",
                  command: "SEARCH FROM nobody@example.invalid", complete: true,
                  note: "完整搜索（非分页），查询表示固定")
    trace.page(mailbox: BOX_A, conn: CONN_A, request_id: "A-SEARCH", tag: "A001",
               command: "SEARCH FROM nobody@example.invalid", empty: true, complete: true,
               source: :wire, note: "回执仅 * SEARCH（无号），A001 OK：完整搜索没有任何匹配")
    trace.request(mailbox: BOX_A, conn: CONN_A, request_id: "A-FETCH", tag: "A002",
                  command: "FETCH 1:* (UID)", set: "1:*", complete: true,
                  note: "既有非分页取数，整箱范围")
    trace.page(mailbox: BOX_A, conn: CONN_A, request_id: "A-FETCH", tag: "A002",
               command: "FETCH 1:* (UID)", set: "1:*", empty: true, complete: true,
               source: :wire, note: "无任何 * FETCH 响应，A002 OK：非分页取数同样确认空箱")

    # ---------- 第二箱：固定 2 序位一页；当前页空；错配空页保留原关联 ----------
    trace.count(mailbox: BOX_B, conn: SHARED, exists: 6, tag: "B-SEL", source: :select,
                note: "SELECT Collect/第二箱… 回执 * 6 EXISTS：服务器登记序位 1–6")

    trace.request(mailbox: BOX_B, conn: SHARED, request_id: "B-P1", tag: "B001",
                  command: "FETCH 1:2 (UID RFC822.SIZE BODY.PEEK[])", set: "1:2",
                  ordinal_range: 1..2, page_index: 1, query_id: "B-fixed-p2")
    trace.page(mailbox: BOX_B, conn: SHARED, request_id: "B-P1", tag: "B001",
               command: "FETCH 1:2 (UID RFC822.SIZE BODY.PEEK[])", set: "1:2",
               covered_range: 1..2, items: [B_MESSAGES[1], B_MESSAGES[2]], source: :wire,
               note: "序位 1–2 真交并已持久归档（UID 101/102）")

    trace.request(mailbox: BOX_B, conn: SHARED, request_id: "B-P2", tag: "B002",
                  command: "FETCH 3:4 (UID RFC822.SIZE BODY.PEEK[])", set: "3:4",
                  ordinal_range: 3..4, page_index: 2, query_id: "B-fixed-p2")
    trace.page(mailbox: BOX_B, conn: SHARED, request_id: "B-P2", tag: "B002",
               command: "FETCH 3:4 (UID RFC822.SIZE BODY.PEEK[])", set: "3:4",
               covered_range: 3..4, empty: true, source: :wire,
               note: "当前页空；但 B-SEL 的 COUNT=6 回执表明序位 5–6 仍在后续范围")

    trace.request(mailbox: BOX_B, conn: SHARED, request_id: "B-P3", tag: "B003",
                  command: "FETCH 5:6 (UID RFC822.SIZE BODY.PEEK[])", set: "5:6",
                  ordinal_range: 5..6, page_index: 3, query_id: "B-fixed-p2")
    trace.page(mailbox: BOX_B, conn: SHARED, request_id: "B-P3", tag: "B003",
               command: "FETCH 5:6 (UID RFC822.SIZE BODY.PEEK[])", set: "5:6",
               covered_range: 3..4, empty: true, source: :program_log,
               origin_request_id: "B-P2",
               note: "与当前请求范围 5:6 不符的空页；其页范围标注 3:4，属 B-P2 旧页，保留原关联，当前 5:6 照常待核")

    # ---------- 共享连接先后换箱：B -> C ----------
    trace.switch(conn: SHARED, from_mailbox: BOX_B, to_mailbox: BOX_C)

    # ---------- 第三箱：首轮只收到总数 5，1–2 真交，服务端确认 3–5 ----------
    trace.count(mailbox: BOX_C, conn: SHARED, exists: 5, tag: "C-SEL", source: :select,
                note: "SELECT Collect/第三箱… 回执 * 5 EXISTS：首轮只声明总量 5")
    trace.request(mailbox: BOX_C, conn: SHARED, request_id: "C-P1", tag: "D001",
                  command: "FETCH 1:2 (UID RFC822.SIZE BODY.PEEK[])", set: "1:2",
                  ordinal_range: 1..2, page_index: 1, query_id: "C-tail-window")
    trace.page(mailbox: BOX_C, conn: SHARED, request_id: "C-P1", tag: "D001",
               command: "FETCH 1:2 (UID RFC822.SIZE BODY.PEEK[])", set: "1:2",
               covered_range: 1..2, items: [C_MESSAGES[1], C_MESSAGES[2]], source: :wire,
               note: "序位 1–2 已真交并持久归档（UID 201/202）；3–5 的具体号尚未核实")
    trace.count(mailbox: BOX_C, conn: SHARED, exists: 5, tag: "D002", source: :status,
                confirmed_remaining: 3..5,
                note: "STATUS 回执确认下一轮仍有序位 3–5（服务器登记结果序位）")

    # ---------- 换箱后冲刷出的 B 旧响应：序位号重合但不是 C 的新一轮结果 ----------
    trace.page(mailbox: BOX_B, conn: SHARED, arrived_mailbox: BOX_C,
               request_id: "B-P1", tag: "B001",
               command: "FETCH 1:2 (UID RFC822.SIZE BODY.PEEK[])", set: "1:2",
               covered_range: 1..2, items: [B_MESSAGES[1], B_MESSAGES[2]], source: :wire,
               note: "B 纪元旧页在 C 选中期间到达；页号 1–2 与 C 当前页重合，但 UID 101/102 与覆盖内容属 B")
    trace.page(mailbox: BOX_B, conn: SHARED, arrived_mailbox: BOX_C,
               request_id: "B-P2", tag: "B002",
               command: "FETCH 3:4 (UID RFC822.SIZE BODY.PEEK[])", set: "3:4",
               covered_range: 3..4, empty: true, source: :wire,
               note: "B 的旧空页在 C 轮次后到达；不得并入 C 的 3:4 覆盖，更不能据此按 COUNT 跳过 C 的 3–5")

    # ---------- 持久归档记录（历史已成功下载并归档的号） ----------
    [[BOX_B, 1, 101, "#{ARCHIVE_ROOT}"], [BOX_B, 2, 102, "#{ARCHIVE_ROOT}"],
     [BOX_C, 1, 201, "#{ARCHIVE_ROOT}"], [BOX_C, 2, 202, "#{ARCHIVE_ROOT}"]].each do |box, pos, uid, _root|
      trace.archive_event(mailbox: box, conn: SHARED, position: pos, uid: uid,
                          path: "archive/#{MC::RangeSupport.slug(box)}/#{pos}.message",
                          sha256: nil)
    end
  end
end

# 核对清单收集器：每个断言记录实际观测，失败不中断后续检查。
class Checks
  attr_reader :results

  def initialize
    @results = []
    @sequence = 0
  end

  def record(id, description, observed)
    @sequence += 1
    condition, detail = yield
    @results << {
      id: id, order: @sequence, description: description,
      passed: !!condition,
      observed: observed.nil? ? nil : JSON.parse(JSON.generate(observed)),
      error: condition ? nil : detail.to_s
    }
  end

  def all_passed?
    @results.all? { |result| result[:passed] }
  end
end

def md_table(headers, rows)
  output = +"| #{headers.join(' | ')} |\n"
  output << "| #{headers.map { |header| '---' }.join(' | ')} |\n"
  rows.each do |row|
    cells = row.map do |cell|
      text = cell.to_s.gsub("|", "\\|").gsub("\n", "<br>")
      text.empty? ? "—" : text
    end
    output << "| #{cells.join(' | ')} |\n"
  end
  output << "\n"
  output
end

def range_text(range)
  return "—" unless range
  "#{range.begin}:#{range.end}"
end

def write_json(path, data)
  FileUtils.mkdir_p(File.dirname(path))
  File.write(path, JSON.pretty_generate(data) + "\n")
end

def render_audit_markdown(audit, plan, checks)
  boxes = audit.mailboxes.values
  output = +"# 排查结果 · GSB1109-PERSONAL-63067\n\n"
  output << "- 生成时间（UTC）：#{audit.generated_at.iso8601}\n"
  output << "- 记录来源：#{audit.trace.source}\n"
  output << "- 核对方式：`ruby examples/gsb1109_personal_63067/run_audit_recovery.rb` 可重跑\n\n"

  output << "## 1. 三个「0」的来处与结账判定\n\n"
  rows = boxes.map do |ledger|
    primary = ledger.findings.first
    source_label = case primary&.kind
                   when MC::ZERO_COMPLETE_SEARCH_EMPTY then "① 完整搜索零匹配（记录可结清）"
                   when MC::ZERO_PAGED_EMPTY_REMAINING then "② 分页当前页空、回执表明后续有范围"
                   when MC::ZERO_COUNT_ONLY then "③ 只声明总量、候选号未核实"
                   else primary&.kind.to_s
                   end
    unconfirmed = ledger.audit_unconfirmed_positions
    settlement = case ledger.settlement
                 when :closed_confirmed_empty then "已结清：确认真空箱（记录）"
                 when :recovery_required then "待恢复补取"
                 when :closed_fully_verified then "已全部核实"
                 else ledger.settlement.to_s
                 end
    [
      ledger.mailbox,
      source_label,
      ledger.extent.to_s,
      ledger.audit_confirmed_positions.join(",") || "—",
      ledger.audit_archived_positions.sort.join(",") || "—",
      unconfirmed ? unconfirmed.to_a.join(",") : "无/不适用",
      settlement
    ]
  end
  output << md_table(
    ["邮箱（实际范围按服务器登记序位）", "0 的来处", "COUNT/登记总量", "已正确确认序位", "持久归档号（跳过重做）", "排查时仍未确认", "结账判定"],
    rows
  )

  output << "## 2. 逐箱请求—范围—回执对应\n\n"
  boxes.each do |ledger|
    output << "### #{ledger.mailbox}\n\n"
    output << "- 连接：`#{ledger.conn}`；查询表示：`#{ledger.query&.canonical}`\n"
    output << "- 服务器 COUNT 回执：#{ledger.counts.map { |event| "`#{event.source}` EXISTS=#{event.exists}" + (event.confirmed_remaining_value ? "，确认剩余 #{range_text(event.confirmed_remaining_value)}" : "") }.join("；")}\n"
    output << "- 排查结论：#{ledger.findings.map { |f| "`#{f.kind}` — #{f.reason}" }.join("；") || "无异常"}\n\n"

    request_rows = ledger.requests.map do |request|
      page = ledger.pages.find { |page_account| page_account.wire_request_id == request.id || page_account.origin_request_id == request.id }
      [
        request.id, request.tag || "—", request.command,
        request.set || "—", range_text(request.ordinal_range),
        page ? (page.content_range ? range_text(page.content_range) : "—") : "无回执记录",
        page ? page.association.to_s : "—"
      ]
    end
    output << md_table(
      ["请求关联ID", "IMAP tag", "实际请求", "sequence-set", "请求序位范围", "页面实际覆盖", "关联判定"],
      request_rows
    )

    if ledger.mismatched_pages.any?
      output << "**错配空页的原关联保留**\n\n"
      ledger.mismatched_pages.each do |page_account|
        event = page_account.event
        output << "- 事件 seq #{event.seq}：当前请求 `#{page_account.wire_request_id}`（请求范围 `#{range_text(page_account.wire_range)}`）返回的空页实际覆盖 `#{range_text(page_account.content_range)}`；"
        output << "该页保留原关联 `#{page_account.origin_request_id}`（原范围 `#{range_text(page_account.origin_range)}`），当前请求范围照常待核；"
        output << "判定 `#{page_account.association}`：#{page_account.reason}\n"
      end
      output << "\n"
    end

    if ledger.foreign_arrivals.any?
      output << "**共享连接换箱后的跨作用域旧响应（不计入本箱）**\n\n"
      foreign_rows = ledger.foreign_arrivals.map do |item|
        [item[:seq], item[:origin_mailbox], item[:tag] || "—",
         item[:covered_range] ? "#{item[:covered_range][0]}:#{item[:covered_range][1]}" : "—",
         (item[:item_positions] || []).join(","), (item[:item_uids] || []).join(","), item[:action]]
      end
      output << md_table(
        ["事件seq", "原始邮箱（原关联）", "tag", "旧页序位", "旧页位置", "旧页UID", "处置"],
        foreign_rows
      )
    end

    plan_for_box = plan.requests_for(ledger.mailbox)
    if plan_for_box.any?
      output << "**恢复计划（各按本箱查询表示）**\n\n"
      output << md_table(
        ["顺序", "恢复请求 sequence-set", "对应序位", "原因"],
        plan_for_box.each_with_index.map { |action, index| [index + 1, "`#{action.sequence_set}`", action.positions.join(","), action.reason] }
      )
    end
    output << "\n"
  end

  output << "## 3. 核对结论（排查部分）\n\n"
  audit_checks = checks.results.select { |result| result[:id].start_with?("A-") || result[:id].start_with?("P-") }
  output << md_table(["检查ID", "核对项", "实际观测", "结果"], audit_checks.map { |result|
    [result[:id], result[:description], JSON.generate(result[:observed]), result[:passed] ? "✅ 通过" : "❌ 失败"]
  })
  output
end

def render_recovery_markdown(audit, plan, result, checks, second_plan, archive)
  output = +"# 恢复结果 · GSB1109-PERSONAL-63067\n\n"
  output << "- 开始（UTC）：#{result.started_at.iso8601}\n"
  output << "- 结束（UTC）：#{result.finished_at&.iso8601}\n"
  output << "- 执行结论：#{result.success? ? "✅ 全部计划动作完成，无异常" : "❌ 存在异常或未完成动作"}\n"
  output << "- 新持久归档邮件数：#{result.archived_writes}\n\n"

  output << "## 1. 实际发出的请求（共享连接，按各箱自己的查询表示）\n\n"
  request_rows = result.requests.map do |entry|
    [entry[:phase], entry[:mailbox], entry[:correlation_tag] || entry[:command] || "—",
     entry[:sequence_set] ? "`#{entry[:sequence_set]}`" : "—",
     entry[:positions] ? entry[:positions].join(",") : "—",
     entry[:attempt] || "—", entry[:reason] || "连接切换"]
  end
  output << md_table(["阶段", "邮箱", "关联标识", "实际 range/set", "目标序位", "尝试", "原因"], request_rows)

  output << "## 2. 各箱恢复与最终对账\n\n"
  final_remaining = result.remaining_unconfirmed(audit)
  rows = audit.mailboxes.values.map do |ledger|
    resolved = result.resolved_positions(ledger.mailbox)
    archived_after = archive.confirmed_positions(ledger.mailbox)
    remaining = final_remaining[ledger.mailbox] || []
    status = if ledger.settlement == :closed_confirmed_empty
               "第一箱：记录结清，未发补取请求"
             elsif remaining.empty?
               "后两箱：范围全部确认并归档，结账"
             else
               "仍未确认：#{remaining.join(",")}"
             end
    [
      ledger.mailbox,
      (plan.skipped_archived[ledger.mailbox] || []).join(","),
      resolved.join(","),
      archived_after.join(","),
      remaining.empty? ? "无" : remaining.join(","),
      status
    ]
  end
  output << md_table(
    ["邮箱", "跳过的持久归档号", "本轮新取回号", "归档后全部已确认号", "恢复后仍未确认", "最终结账"],
    rows
  )

  output << "## 3. 不重做与防遗漏验证\n\n"
  output << "- 第二箱连接实际 FETCH 集合：`#{result.requests.select { |e| e[:phase] == :fetch && e[:mailbox] == BOX_B }.map { |e| e[:sequence_set] }.join("`, `")}`\n"
  output << "- 第三箱连接实际 FETCH 集合：`#{result.requests.select { |e| e[:phase] == :fetch && e[:mailbox] == BOX_C }.map { |e| e[:sequence_set] }.join("`, `")}`\n"
  output << "- 归档中已持久确认的 1、2 号在恢复请求中从未出现（见 checks `R-02`/`R-03`）。\n"
  output << "- 恢复后用同一审计台账与最新归档重新规划，剩余动作数 = #{second_plan.actions.size}（应为 0），证明已归档号不会被重做。\n"
  output << "- 没有任何范围仅凭最新 COUNT 被跳过：计划的候选宇宙来自服务器登记序位 `1..COUNT` 与服务端确认剩余区间，排除项只有「正确关联页面已覆盖」或「持久归档已确认」。\n\n"

  output << "## 4. 异常与重试\n\n"
  if result.anomalies.any?
    output << "```json\n#{JSON.pretty_generate(result.anomalies)}\n```\n\n"
  else
    output << "无关联错配或空恢复页；每个计划动作均一次通过范围校验。\n\n"
  end

  output << "## 5. 全部核对清单\n\n"
  output << md_table(["检查ID", "核对项", "实际观测", "结果"], checks.results.map { |result_item|
    [result_item[:id], result_item[:description], JSON.generate(result_item[:observed]),
     result_item[:passed] ? "✅ 通过" : "❌ 失败#{result_item[:error] ? "（#{result_item[:error]}）" : ""}"]
  })
  output
end

def render_readme(checks)
  <<~MD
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

    - 第一箱 `#{BOX_A}`：完整 `SEARCH` 零匹配，且非分页 `FETCH 1:*` 无响应、`EXISTS=0`，**从记录结清为真空箱**。
    - 第二箱 `#{BOX_B}`：固定 2 序位分页；`3:4` 当前页空但 `COUNT=6` 表明后续有 `5:6`；另有一轮返回覆盖 `3:4` 的错配空页，已保留其对 `B-P2/3:4` 的原关联，当前 `5:6` 待核；共享连接切到丙箱后冲刷的 B 旧页（UID 101/102）按原作用域路由，不并入丙箱。恢复按 B 自己的分页表示补取 `3:4`、`5:6` 并归档。
    - 第三箱 `#{BOX_C}`：首轮只声明总数 5，序位 1–2（UID 201/202）已真交归档，服务端确认剩余 `3:5`；审计将其判为「只声明总量」，恢复按 C 的尾区间表示补取 `3:5` 并归档。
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

    #{checks.all_passed? ? "全部 #{checks.results.size} 项断言通过。" : "存在失败项，见 checks.json 与恢复结果.md。"}
  MD
end

# ---------------- 主流程 ----------------
FileUtils.rm_rf(ARCHIVE_ROOT)
FileUtils.mkdir_p(REPORT_DIR)

archive = MC::ArchiveStore.new(root: ARCHIVE_ROOT)
# 历史轮次已成功下载并持久确认的号：只播种乙/丙的 1、2。
archive.seed_message!(BOX_B, 1, B_MESSAGES[1].body, seqno: 1, uid: 101, subject: B_MESSAGES[1].subject, source: "prior-run")
archive.seed_message!(BOX_B, 2, B_MESSAGES[2].body, seqno: 2, uid: 102, subject: B_MESSAGES[2].subject, source: "prior-run")
archive.seed_message!(BOX_C, 1, C_MESSAGES[1].body, seqno: 1, uid: 201, subject: C_MESSAGES[1].subject, source: "prior-run")
archive.seed_message!(BOX_C, 2, C_MESSAGES[2].body, seqno: 2, uid: 202, subject: C_MESSAGES[2].subject, source: "prior-run")

trace = build_trace
audit = MC.audit(trace, archive: archive)
plan = MC.plan(audit, archive: archive)

# 脚本化「下一轮」服务器：承载各箱真实当前状态；B/C 共用同一连接实例。
server = MC::ScriptedConnection.new(
  BOX_A => { messages: [] },
  BOX_B => { messages: B_MESSAGES.values },
  BOX_C => { messages: C_MESSAGES.values }
)
runner = MC::RecoveryRunner.new(server, archive: archive)
result = runner.run(plan)

# 恢复后再规划一次：归档已全覆盖，不应再有动作。
second_plan = MC::RecoveryPlanner.new(audit, archive: archive).plan

checks = Checks.new

def add_check(checks, id, description, observed)
  checks.record(id, description, observed) do
    yield
  end
end

# ---- A 组：第一箱记录结清 ----
a_ledger = audit[BOX_A]
add_check(checks, "A-01", "第一箱被判定为 closed_confirmed_empty", a_ledger.settlement) do
  [a_ledger.settlement == :closed_confirmed_empty, "settlement=#{a_ledger.settlement}"]
end
add_check(checks, "A-02", "第一箱零来源为完整搜索零匹配", a_ledger.findings.map { |f| f.kind }) do
  [a_ledger.findings.any? { |f| f.kind == MC::ZERO_COMPLETE_SEARCH_EMPTY }, "findings=#{a_ledger.findings.map(&:kind).inspect}"]
end
add_check(checks, "A-03", "非分页 FETCH 1:* 空回执同样确认空箱", a_ledger.verified_empty_complete) do
  [a_ledger.complete_empty_fetch?, "verified_empty_complete=#{a_ledger.verified_empty_complete.inspect}"]
end
add_check(checks, "A-04", "第一箱 COUNT=0 且无未确认位置", { extent: a_ledger.extent, unconfirmed: a_ledger.unconfirmed_positions }) do
  [a_ledger.extent == 0 && a_ledger.unconfirmed_positions.nil?, "extent=#{a_ledger.extent}"]
end
add_check(checks, "A-05", "恢复计划不为第一箱生成任何请求", plan.requests_for(BOX_A).map(&:sequence_set)) do
  [plan.requests_for(BOX_A).empty?, "actions=#{plan.requests_for(BOX_A).size}"]
end

# ---- B 组：第二箱分页/错配/共享连接 ----
b_ledger = audit[BOX_B]
add_check(checks, "B-01", "第二箱判定需要恢复", b_ledger.settlement) do
  [b_ledger.settlement == :recovery_required, "settlement=#{b_ledger.settlement}"]
end
add_check(checks, "B-02", "识别分页空页但后续有范围", b_ledger.findings.map { |f| f.kind }) do
  [b_ledger.findings.any? { |f| f.kind == MC::ZERO_PAGED_EMPTY_REMAINING }, "findings=#{b_ledger.findings.map(&:kind).inspect}"]
end
add_check(checks, "B-03", "错配空页被保留原关联（当前 B-P3/5:6，实际覆盖 3:4，原关联 B-P2）",
          b_ledger.mismatched_pages.map { |p| { wire: p.wire_request_id, origin: p.origin_request_id, range: p.content_range&.to_s, association: p.association } }) do
  page = b_ledger.mismatched_pages.first
  ok = page && page.wire_request_id == "B-P3" && page.origin_request_id == "B-P2" &&
       page.content_range == (3..4) && page.association == :range_mismatch
  [ok, page ? page.to_h : "no mismatch page"]
end
add_check(checks, "B-04", "排查时第二箱未确认位置为 3,4,5,6", b_ledger.audit_unconfirmed_positions) do
  [b_ledger.audit_unconfirmed_positions == [3, 4, 5, 6], "unconfirmed=#{b_ledger.audit_unconfirmed_positions.inspect}"]
end
add_check(checks, "B-05", "共享连接换箱后 B 旧页路由回 B 作用域（重复/跨作用域）",
          b_ledger.cross_scope_routed.map { |p| { association: p[:association].to_s, mailbox: p[:mailbox], uids: p[:items]&.map { |i| i[:uid] } } }) do
  routed = b_ledger.cross_scope_routed
  ok = routed.any? { |p| p[:association] == :duplicate_stale && p[:items].any? { |i| i[:uid] == 101 } } &&
       routed.any? { |p| p[:association] == :stale_foreign }
  [ok, routed.map { |p| p[:association] }.inspect]
end
c_ledger = audit[BOX_C]
add_check(checks, "B-06", "丙箱把 B 旧响应记为跨作用域到达且未计入自身覆盖",
          c_ledger.foreign_arrivals.map { |item| { origin: item[:origin_mailbox], uids: item[:item_uids] } }) do
  ok = c_ledger.foreign_arrivals.size == 2 &&
       c_ledger.foreign_arrivals.all? { |item| item[:origin_mailbox] == BOX_B } &&
       c_ledger.matched_positions.to_a.sort == [1, 2]
  [ok, { foreign: c_ledger.foreign_arrivals.size, c_matched: c_ledger.matched_positions.to_a }]
end

# ---- C 组：第三箱只声明总量 ----
add_check(checks, "C-01", "第三箱零来源为只声明总量", c_ledger.findings.map { |f| f.kind }) do
  [c_ledger.findings.any? { |f| f.kind == MC::ZERO_COUNT_ONLY }, "findings=#{c_ledger.findings.map(&:kind).inspect}"]
end
add_check(checks, "C-02", "第三箱排查时未确认位置为 3,4,5（服务端确认剩余 3–5）", c_ledger.audit_unconfirmed_positions) do
  [c_ledger.audit_unconfirmed_positions == [3, 4, 5], "unconfirmed=#{c_ledger.audit_unconfirmed_positions.inspect}"]
end
add_check(checks, "C-03", "第三箱已真交并归档的号仅 1,2（UID 201/202）",
          { matched: c_ledger.matched_positions.to_a.sort, archived_at_audit: c_ledger.audit_archived_positions }) do
  [c_ledger.matched_positions.to_a.sort == [1, 2] && c_ledger.audit_archived_positions == [1, 2],
   "matched=#{c_ledger.matched_positions.to_a.sort.inspect} archived=#{c_ledger.audit_archived_positions.inspect}"]
end

# ---- P 组：计划 ----
add_check(checks, "P-01", "乙箱恢复计划按自身固定分页表示为 3:4 与 5:6",
          plan.requests_for(BOX_B).map { |a| a.sequence_set }) do
  [plan.requests_for(BOX_B).map(&:sequence_set) == ["3:4", "5:6"], "sets=#{plan.requests_for(BOX_B).map(&:sequence_set).inspect}"]
end
add_check(checks, "P-02", "丙箱恢复计划按确认尾区间为 3:5", plan.requests_for(BOX_C).map { |a| a.sequence_set }) do
  [plan.requests_for(BOX_C).map(&:sequence_set) == ["3:5"], "sets=#{plan.requests_for(BOX_C).map(&:sequence_set).inspect}"]
end
add_check(checks, "P-03", "计划跳过的持久归档号：乙/丙均为 1,2", plan.skipped_archived) do
  [plan.skipped_archived[BOX_B] == [1, 2] && plan.skipped_archived[BOX_C] == [1, 2], "skipped=#{plan.skipped_archived.inspect}"]
end
add_check(checks, "P-04", "计划不把任何空页/COUNT 当作覆盖而漏掉 3–6",
          plan.mailbox_plans.transform_values { |plan_box| plan_box[:outstanding_positions] }) do
  outstanding_b = plan.mailbox_plans[BOX_B][:outstanding_positions]
  outstanding_c = plan.mailbox_plans[BOX_C][:outstanding_positions]
  [outstanding_b == [3, 4, 5, 6] && outstanding_c == [3, 4, 5],
   { b: outstanding_b, c: outstanding_c }]
end

# ---- R 组：恢复执行 ----
add_check(checks, "R-01", "恢复执行成功且无异常", { success: result.success?, anomalies: result.anomalies.size }) do
  [result.success? && result.anomalies.empty?, result.anomalies.inspect]
end
b_fetch_sets = server.fetch_sets_for(BOX_B)
c_fetch_sets = server.fetch_sets_for(BOX_C)
add_check(checks, "R-02", "共享连接上乙箱实际只请求 3:4、5:6（未重读归档 1,2）", b_fetch_sets) do
  [b_fetch_sets == ["3:4", "5:6"], "b_fetch_sets=#{b_fetch_sets.inspect}"]
end
add_check(checks, "R-03", "共享连接上丙箱实际只请求 3:5（未重读归档 1,2）", c_fetch_sets) do
  [c_fetch_sets == ["3:5"], "c_fetch_sets=#{c_fetch_sets.inspect}"]
end
add_check(checks, "R-04", "乙箱本轮新确认归档 3,4,5,6", result.resolved_positions(BOX_B)) do
  [result.resolved_positions(BOX_B) == [3, 4, 5, 6], "resolved=#{result.resolved_positions(BOX_B).inspect}"]
end
add_check(checks, "R-05", "丙箱本轮新确认归档 3,4,5", result.resolved_positions(BOX_C)) do
  [result.resolved_positions(BOX_C) == [3, 4, 5], "resolved=#{result.resolved_positions(BOX_C).inspect}"]
end
final_remaining = result.remaining_unconfirmed(audit)
add_check(checks, "R-06", "恢复后后两箱均无未确认位置，第一箱不在补取对账内", final_remaining) do
  [final_remaining[BOX_B] == [] && final_remaining[BOX_C] == [] && !final_remaining.key?(BOX_A),
   "remaining=#{final_remaining.inspect}"]
end
add_check(checks, "R-07", "归档目录包含乙 1–6、丙 1–5 的 sidecar 与原始字节",
          { b: archive.confirmed_positions(BOX_B), c: archive.confirmed_positions(BOX_C) }) do
  [archive.confirmed_positions(BOX_B) == (1..6).to_a && archive.confirmed_positions(BOX_C) == (1..5).to_a,
   "b=#{archive.confirmed_positions(BOX_B).inspect} c=#{archive.confirmed_positions(BOX_C).inspect}"]
end
sha_ok = ([BOX_B] * 6).each_with_index.all? do |box, index|
  position = index + 1
  sidecar = JSON.parse(File.read(File.join(ARCHIVE_ROOT, MC::RangeSupport.slug(box), "#{position}.json")))
  bytes = File.read(File.join(ARCHIVE_ROOT, MC::RangeSupport.slug(box), "#{position}.message"))
  sidecar["sha256"] == MC::RangeSupport.sha256_hex(bytes)
end && (1..5).all? do |position|
  sidecar = JSON.parse(File.read(File.join(ARCHIVE_ROOT, MC::RangeSupport.slug(BOX_C), "#{position}.json")))
  bytes = File.read(File.join(ARCHIVE_ROOT, MC::RangeSupport.slug(BOX_C), "#{position}.message"))
  sidecar["sha256"] == MC::RangeSupport.sha256_hex(bytes)
end
add_check(checks, "R-08", "归档 sidecar 的 sha256 与原始邮件字节一致", sha_ok) do
  [sha_ok, "sha256 verification #{sha_ok ? 'passed' : 'failed'}"]
end
add_check(checks, "R-09", "恢复后重新规划动作数为 0（已归档号不重做）", second_plan.actions.size) do
  [second_plan.actions.empty?, "second_plan_actions=#{second_plan.actions.size}"]
end
add_check(checks, "R-10", "共享连接按 B→C 顺序各执行一次 SELECT（换箱状态明确）",
          result.requests.select { |entry| entry[:phase] == :select }.map { |entry| entry[:mailbox] }) do
  selects = result.requests.select { |entry| entry[:phase] == :select }.map { |entry| entry[:mailbox] }
  [selects == [BOX_B, BOX_C], "selects=#{selects.inspect}"]
end
add_check(checks, "R-11", "台账可 JSON 序列化且往返一致（trace from_json）", nil) do
  json = trace.to_json
  restored = MC::Trace.from_json(json)
  [restored.events.size == trace.events.size && restored.queries.keys.sort == trace.queries.keys.sort,
   { events: restored.events.size, queries: restored.queries.keys }]
end

# ---------------- 写产物 ----------------
write_json(File.join(REPORT_DIR, "recorded-trace.json"), JSON.parse(trace.to_json))
write_json(File.join(REPORT_DIR, "ledger-audit.json"), audit.to_h)
write_json(File.join(REPORT_DIR, "ledger-recovery.json"), {
  plan: plan.to_h,
  result: result.to_h(audit: audit),
  second_plan_action_count: second_plan.actions.size,
  second_plan: second_plan.to_h
})
write_json(File.join(REPORT_DIR, "checks.json"), {
  question_id: "GSB1109-PERSONAL-63067",
  generated_at: Time.now.utc.iso8601,
  total: checks.results.size,
  passed: checks.results.count { |r| r[:passed] },
  failed: checks.results.count { |r| !r[:passed] },
  checks: checks.results
})

audit_md = render_audit_markdown(audit, plan, checks)
recovery_md = render_recovery_markdown(audit, plan, result, checks, second_plan, archive)
readme_md = render_readme(checks)
File.write(File.join(REPORT_DIR, "排查结果.md"), audit_md)
File.write(File.join(REPORT_DIR, "恢复结果.md"), recovery_md)
File.write(File.join(REPORT_DIR, "README.md"), readme_md)

# ---------------- 控制台汇总 ----------------
puts "=" * 72
puts "GSB1109-PERSONAL-63067 audit+recovery"
puts "reports: #{REPORT_DIR}"
checks.results.each do |result_item|
  mark = result_item[:passed] ? "PASS" : "FAIL"
  puts "[#{mark}] #{result_item[:id]} #{result_item[:description]}"
  unless result_item[:passed]
    puts "       observed=#{JSON.generate(result_item[:observed])} error=#{result_item[:error]}"
  end
end
passed = checks.results.count { |r| r[:passed] }
puts "-" * 72
puts "checks: #{passed}/#{checks.results.size} passed"
puts "A=#{audit[BOX_A].settlement} B=#{audit[BOX_B].settlement} C=#{audit[BOX_C].settlement}"
puts "recovery success=#{result.success?} archive_writes=#{result.archived_writes} second_plan_actions=#{second_plan.actions.size}"
exit(checks.all_passed? ? 0 : 1)
