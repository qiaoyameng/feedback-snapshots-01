require "csv"

module DailyReport
  module ReportRender
    module_function

    CSV_COLUMNS = [
      ["row_id", "行号"],
      ["section", "分区"],
      ["item_id", "来件ID"],
      ["request_id", "原请求ID"],
      ["business_date", "业务日"],
      ["warehoused_at", "入仓时间"],
      ["intake_channel", "入仓渠道"],
      ["status", "状态"],
      ["district", "行政区"],
      ["store_id", "门店稳定ID"],
      ["store_name", "门店名称"],
      ["geo_code", "地理标识"],
      ["receipt_id", "正式回执ID"],
      ["receipt_number", "回执编号"],
      ["resolved_by", "归属依据"],
      ["previous_store_id", "变更前稳定ID"],
      ["rename_order_id", "更名签批ID"],
      ["rename_changed_at", "归属变更时间"],
      ["pending_reason", "待核原因"],
      ["review_action", "待核处理动作"],
      ["request_sha256", "原请求证据SHA256"],
      ["receipt_sha256", "回执证据SHA256"],
      ["documents", "来件单据"]
    ].freeze

    def row_to_csv_fields(row, section)
      change = row["attribution_change"] || {}
      evidence = row["evidence"] || {}
      docs = (row["line_items"] || []).map do |doc|
        "#{doc['doc_no']}:#{doc['title']}×#{doc['copies']}"
      end.join("；")
      {
        "row_id" => row["row_id"],
        "section" => section,
        "item_id" => row["item_id"],
        "request_id" => row["request_id"],
        "business_date" => row["business_date"],
        "warehoused_at" => row["warehoused_at"],
        "intake_channel" => row["intake_channel"],
        "status" => row["status"],
        "district" => row["district"],
        "store_id" => row["store_id"],
        "store_name" => row["store_name"],
        "geo_code" => row["geo_code"] || row.dig("name_disambiguation", "geo_code"),
        "receipt_id" => row["receipt_id"] || row.dig("name_disambiguation", "receipt_id"),
        "receipt_number" => row["receipt_number"],
        "resolved_by" => row["resolved_by"],
        "previous_store_id" => change["from_store_id"],
        "rename_order_id" => change["rename_order_id"],
        "rename_changed_at" => change["changed_at"],
        "pending_reason" => row["pending_reason"],
        "review_action" => row["review_action"],
        "request_sha256" => evidence["request_sha256"],
        "receipt_sha256" => evidence["receipt_sha256"],
        "documents" => docs
      }
    end

    def to_csv(report)
      CSV.generate(headers: true, write_headers: true) do |csv|
        csv << CSV_COLUMNS.map(&:last)
        report["rows"].each do |row|
          csv << CSV_COLUMNS.map { |key, _| row_to_csv_fields(row, "resolved")[key] }
        end
        report["pending_rows"].each do |row|
          csv << CSV_COLUMNS.map { |key, _| row_to_csv_fields(row, "pending_verification")[key] }
        end
      end
    end

    def to_markdown(report)
      lines = []
      lines << "#{report['title']}"
      lines << ""
      lines << "- 日报编号：`#{report['report_id']}`（版本 v#{report['version']}）"
      lines << "- 上报业务日/期间：`#{report['business_date']}`"
      lines << "- 生成时间：`#{report['built_at']}`"
      lines << "- 状态：#{report['status_label'] || report['status']}"
      if report["sent_to"]
        lines << "- 发送对象：#{report['sent_to_label'] || report['sent_to']}（发送时间 `#{report['sent_at']}`，发出后冻结为不可变快照）"
      end
      if report["supersedes"]
        lines << "- 替代版本：`#{report['supersedes']}`（依据更名签批 `#{report['rename_order_id']}`）"
      end
      lines << ""

      lines << "## 一、合并结果概览"
      lines << ""
      lines << "| 行政区 | 门店稳定 ID | 门店名称 | 来件数 | 说明 |"
      lines << "| --- | --- | --- | ---: | --- |"
      report["summary"]["by_store"].each do |entry|
        name = entry["store_name"]
        note = entry["note"] || ""
        lines << "| #{entry['district'] || '—'} | `#{entry['store_id'] || '待核'}` | #{name} | #{entry['item_count']} | #{note} |"
      end
      pending_count = report["summary"]["pending_verification"]
      lines << "| 未分区 | `PENDING` | 同名「东站」缺区行 | #{pending_count} | 继续待核，不归入任一稳定 ID |" if pending_count.positive?
      lines << ""
      lines << "合计：已归属 #{report['summary']['resolved_rows']} 件；待核 #{pending_count} 件；来件总数 #{report['summary']['total_incoming_items']} 件。"
      lines << ""

      lines << "## 二、已归属明细（#{report['summary']['resolved_rows']} 件）"
      lines << ""
      lines << "| 行号 | 来件ID | 原请求 | 入仓时间 | 区 | 门店稳定ID | 名称 | 正式回执/地理标识 | 归属变更 | 证据 |"
      lines << "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"
      report["rows"].each do |row|
        change = row["attribution_change"]
        change_text = if change
                        "`#{change['from_store_id']}` → `#{change['to_store_id']}`（#{change['rename_order_id']}）"
                      else
                        "无"
                      end
        receipt = "#{row['receipt_id']} / `#{row['geo_code']}`"
        evidence = "请求 `#{Support.short_hash(row.dig('evidence', 'request_sha256'))}`；回执 `#{Support.short_hash(row.dig('evidence', 'receipt_sha256'))}`"
        lines << "| #{row['row_id']} | #{row['item_id']} | #{row['request_id']} | #{row['warehoused_at']} | #{row['district']} | `#{row['store_id']}` | #{row['store_name']} | #{receipt} | #{change_text} | #{evidence} |"
      end
      lines << ""

      lines << "## 三、待核行（#{pending_count} 件）"
      lines << ""
      if report["pending_rows"].empty?
        lines << "无。"
      else
        lines << "| 行号 | 来件ID | 原请求 | 入仓时间 | 原始名称 | 待核原因 | 处理动作 | 原请求证据 |"
        lines << "| --- | --- | --- | --- | --- | --- | --- | --- |"
        report["pending_rows"].each do |row|
          lines << "| #{row['row_id']} | #{row['item_id']} | #{row['request_id']} | #{row['warehoused_at']} | #{row['store_name']} | #{row['pending_reason']} | #{row['review_action']} | `#{row.dig('evidence', 'request_sha256')[0, 12]}` |"
        end
      end
      lines << ""

      lines << "## 四、口径与证据说明"
      lines << ""
      report["notes"].each { |note| lines << "- #{note}" }
      lines << ""
      lines << "所有原始请求与两份正式回执均原样留存于 `daily_report/output/evidence/`，并在 `evidence_manifest.json` 中登记 SHA-256；报告行通过证据哈希引用，不覆盖、不改写首次入仓证据。"
      lines << ""
      lines.join("\n")
    end

    def reopen_text(report)
      lines = []
      lines << "================================================================"
      lines << "重开财务已发日报（只读快照）：#{report['report_id']}"
      lines << "业务日：#{report['business_date']}　发送财务时间：#{report['sent_at']}"
      lines << "快照状态：#{report['status_label'] || report['status']}（文件冻结，重开不会改写）"
      lines << "================================================================"
      lines << ""
      lines << "【旧归属视图】按发送当时的门店档案与回执地理标识合并："
      report["summary"]["by_store"].each do |entry|
        lines << format("  - %<district>s | 原稳定 ID %<store_id>s | 名称「%<name>s」 | %<count>d 件",
                        district: entry["district"], store_id: entry["store_id"],
                        name: entry["store_name"], count: entry["item_count"])
        entry["item_ids"].each { |item_id| lines << "      · #{item_id}" }
      end
      report["pending_rows"].each do |row|
        lines << "  - 待核：#{row['item_id']}（缺区，继续待核）"
      end
      lines << ""
      lines << "说明：本快照保留更名签批之前的旧归属（甲区 4 件仍挂 `MD-JIA-DZ-001`）；"
      lines << "更名后的新归属见 v2 日报与定向重发清单，不回写本财务副本。"
      lines << "================================================================"
      lines.join("\n")
    end

    def resend_notice(package)
      affected = package["affected"]
      lines = []
      lines << "# 定向重发说明：#{package['trigger']['rename_order_id']}"
      lines << ""
      lines << "- 重发包编号：`#{package['package_id']}`"
      lines << "- 生成时间：`#{package['created_at']}`"
      lines << "- 触发事件：#{package['trigger']['event_label']}（签批时间 `#{package['trigger']['signed_at']}`）"
      lines << "- 影响期间：#{package['scope']['periods'].join('、')}"
      lines << "- 真正受影响的归属更正：#{affected['row_count']} 件，`#{affected['periods'].first['from_store_id']}` → `#{affected['periods'].first['to_store_id']}`"
      lines << ""
      lines << "## 本次重发内容（仅受影响行）"
      lines << ""
      lines << "| 更正号 | 来件ID | 业务日 | 变更前归属 | 变更后归属 | 更名签批 |"
      lines << "| --- | --- | --- | --- | --- | --- |"
      package["corrections"].each do |correction|
        before = "#{correction['attribution_before']['district']} `#{correction['attribution_before']['store_id']}`"
        after = "#{correction['attribution_after']['district']} `#{correction['attribution_after']['store_id']}`"
        lines << "| #{correction['correction_id']} | #{correction['item_id']} | #{correction['business_date']} | #{before} | #{after} | #{correction['rename_order_id']} |"
      end
      lines << ""
      lines << "## 明确不重发的部分"
      lines << ""
      package["excluded"]["unchanged_store_rows"].each do |entry|
        lines << "- #{entry['district']} `#{entry['store_id']}`「#{entry['store_name']}」#{entry['item_count']} 件（#{entry['item_ids'].join('、')}）：归属未受更名影响，保持原日报口径，不重发。"
      end
      pending_exclusion = package["excluded"]["pending_rows"]
      lines << "- 缺区待核行 #{pending_exclusion['item_count']} 件（#{pending_exclusion['item_ids'].join('、')}）：归属未定，继续待核，不随更名重发。"
      unless package["excluded"]["periods_out_of_scope"].empty?
        lines << "- 范围外期间：#{package['excluded']['periods_out_of_scope'].join('、')} 不纳入本次重发。"
      end
      lines << ""
      lines << "首次未区分同名「东站」的全部原始请求与两份正式回执证据仍保存在 `daily_report/output/evidence/`，可逐行核验。"
      lines.join("\n")
    end

    def pending_markdown(pending)
      lines = []
      lines << "# 缺区待核清单（业务日 #{pending['business_date']}）"
      lines << ""
      lines << "- 待核行数：#{pending['pending_count']}"
      lines << "- 生成时间：`#{pending['generated_at']}`"
      lines << ""
      lines << "| 来件ID | 原请求ID | 入仓时间 | 原始名称 | 待核原因 | 处理动作 | 原请求证据 |"
      lines << "| --- | --- | --- | --- | --- | --- | --- |"
      pending["rows"].each do |row|
        lines << "| #{row['item_id']} | #{row['request_id']} | #{row['warehoused_at']} | #{row['store_name']} | #{row['pending_reason']} | #{row['review_action']} | `#{row.dig('evidence', 'request_sha256')[0, 12]}` |"
      end
      lines << ""
      lines << "在补齐行政区与带地理标识的正式回执之前，该行不并入甲区或乙区计数。"
      lines.join("\n")
    end
  end
end
