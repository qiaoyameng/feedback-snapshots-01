# frozen_string_literal: true

require "fileutils"

module MeterReconciliation
  module ReportWriter
    LINE_HEADERS = %w[
      version_id line_key device_id cycle_id event_no shift_date shift occurred_at
      segment_index baseline_kind baseline_reading previous_reading
      original_reading reading increment status change
      correction_id restart_id source_file source_row pending_reasons
    ].freeze

    module_function

    def write_all(ledger, out_dir)
      FileUtils.mkdir_p(out_dir)
      versions = ledger.store.history

      write_batches(ledger, out_dir)
      versions.each { |version| write_version_details(version, out_dir) }
      write_diffs(versions, out_dir)
      write_archive(ledger, out_dir)
      write_source_documents(ledger, out_dir)
      write_receipts(ledger, out_dir)
      write_import_log(ledger, out_dir)
      write_reread_metrics(versions, out_dir)
      write_acknowledgements(ledger, out_dir)
      write_summary(ledger, out_dir)
      ledger.save_json(File.join(out_dir, "ledger_snapshot.json"))
      out_dir
    end

    def write_archive(ledger, out_dir, version_id = nil)
      FileUtils.mkdir_p(out_dir)
      version = version_id ? ledger.version(version_id) : ledger.current_version
      CsvIo.write_csv(
        File.join(out_dir, "archive_increments.csv"), LINE_HEADERS,
        version.lines.map { |line| line_row(line) }
      )
      pending_rows = version.pending_groups.flat_map do |group|
        group.issues.map do |issue|
          {
            "version_id" => version.id, "group_key" => group.group_key,
            "device_id" => group.device_id, "cycle_id" => group.cycle_id,
            "status" => group.status, "issue_code" => issue.code,
            "issue_ref" => issue.ref, "message" => issue.message
          }
        end
      end
      CsvIo.write_csv(
        File.join(out_dir, "archive_pending_reasons.csv"),
        %w[version_id group_key device_id cycle_id status issue_code issue_ref message],
        pending_rows
      )
      CsvIo.write_csv(
        File.join(out_dir, "archive_pending_lines.csv"), LINE_HEADERS,
        version.lines.select { |line| line.status == "pending" }.map { |line| line_row(line) }
      )
      version.id
    end

    def write_batches(ledger, out_dir)
      rows = ledger.store.history.map do |version|
        {
          "version_id" => version.id, "sequence" => version.sequence, "kind" => version.kind,
          "trigger" => version.trigger, "created_at" => version.created_at,
          "parent_id" => version.parent_id, "confirmed_total" => version.confirmed_total,
          "confirmed_groups" => version.confirmed_groups.map(&:group_key).join(";"),
          "pending_groups" => version.pending_group_keys.join(";"),
          "replacements" => version.replacements.size,
          "applied_corrections" => version.applied_correction_ids.join(";"),
          "reread_total" => version.stats["reread_total"] || 0
        }
      end
      CsvIo.write_csv(
        File.join(out_dir, "batches.csv"),
        %w[version_id sequence kind trigger created_at parent_id confirmed_total
           confirmed_groups pending_groups replacements applied_corrections reread_total],
        rows
      )
    end

    def write_version_details(version, out_dir)
      CsvIo.write_csv(
        File.join(out_dir, "increments_#{version.id}.csv"), LINE_HEADERS,
        version.lines.map { |line| line_row(line) }
      )
    end

    def write_diffs(versions, out_dir)
      versions.each_cons(2) do |from_version, to_version|
        diff = from_version.diff_against(to_version)
        diff_rows = diff.entries.map do |entry|
          {
            "from_version" => diff.from_version_id, "to_version" => diff.to_version_id,
            "line_key" => entry.line_key, "device_id" => entry.device_id,
            "cycle_id" => entry.cycle_id, "event_no" => entry.event_no, "change" => entry.change,
            "old_reading" => entry.old_line&.reading, "new_reading" => entry.new_line&.reading,
            "old_increment" => entry.old_line&.increment, "new_increment" => entry.new_line&.increment,
            "old_status" => entry.old_line&.status, "new_status" => entry.new_line&.status
          }
        end
        CsvIo.write_csv(
          File.join(out_dir, "diff_#{diff.from_version_id}_#{diff.to_version_id}.csv"),
          %w[from_version to_version line_key device_id cycle_id event_no change
             old_reading new_reading old_increment new_increment old_status new_status],
          diff_rows
        )
        rep_rows = diff.replacements.map do |rep|
          rep.to_h.transform_values { |value| value.is_a?(Array) ? value.join(";") : value }
        end
        CsvIo.write_csv(
          File.join(out_dir, "replacements_#{diff.from_version_id}_#{diff.to_version_id}.csv"),
          %w[line_key device_id cycle_id event_no correction_id old_version_id new_version_id kind
             old_reading new_reading old_increment new_increment followers],
          rep_rows
        )
      end
    end

    def write_source_documents(ledger, out_dir)
      rows = ledger.inbox.all_events.sort_by(&:identity_key).map do |event|
        {
          "source_file" => event.source&.file, "source_row" => event.source&.row,
          "source_label" => event.source&.label, "device_id" => event.device_id,
          "cycle_id" => event.cycle_id, "event_no" => event.event_no,
          "occurred_at" => event.occurred_at_text, "reported_reading" => event.reading,
          "receipt_id" => ledger.inbox.receipt_for(event.device_id, event.cycle_id, event.event_no)&.receipt_id
        }
      end
      CsvIo.write_csv(
        File.join(out_dir, "source_documents.csv"),
        %w[source_file source_row source_label device_id cycle_id event_no occurred_at
           reported_reading receipt_id],
        rows
      )
    end

    def write_receipts(ledger, out_dir)
      rows = ledger.inbox.receipts.values.map do |receipt|
        device_id, cycle_id, event_no = receipt.key.split("|", 3)
        {
          "receipt_id" => receipt.receipt_id, "key" => receipt.key,
          "device_id" => device_id, "cycle_id" => cycle_id, "event_no" => event_no,
          "received_at" => receipt.received_at, "source_file" => receipt.source_file,
          "source_row" => receipt.source_row, "delivery_attempts" => receipt.delivery_attempts
        }
      end.sort_by { |row| row["receipt_id"] }
      CsvIo.write_csv(
        File.join(out_dir, "receipts.csv"),
        %w[receipt_id key device_id cycle_id event_no received_at source_file source_row
           delivery_attempts],
        rows
      )
    end

    def write_import_log(ledger, out_dir)
      CsvIo.write_csv(
        File.join(out_dir, "import_log.csv"),
        %w[file imported_at rows accepted duplicates],
        ledger.inbox.import_log
      )
    end

    def write_reread_metrics(versions, out_dir)
      rows = []
      versions.each do |version|
        (version.stats["reread_rows_by_group"] || {}).each do |group_key, count|
          rows << { "version_id" => version.id, "granularity" => "group",
                    "group_key" => group_key, "shift_bucket" => "*", "reread_rows" => count }
        end
        (version.stats["reread_rows_by_shift"] || {}).each do |bucket_key, count|
          group_key, shift_bucket = bucket_key.split("#", 2)
          rows << { "version_id" => version.id, "granularity" => "shift",
                    "group_key" => group_key, "shift_bucket" => shift_bucket, "reread_rows" => count }
        end
      end
      CsvIo.write_csv(
        File.join(out_dir, "reread_metrics.csv"),
        %w[version_id granularity group_key shift_bucket reread_rows], rows
      )
    end

    def write_acknowledgements(ledger, out_dir)
      rows = ledger.acks.flat_map do |version_id, acks|
        acks.map { |ack| { "version_id" => version_id, "party" => ack["party"], "at" => ack["at"] } }
      end
      CsvIo.write_csv(
        File.join(out_dir, "downstream_confirmations.csv"),
        %w[version_id party at], rows
      )
    end

    def write_summary(ledger, out_dir)
      lines = ["# 计量产量重核对账报告", "", "生成时间：#{ledger.now_iso}", ""]
      ledger.store.history.each do |version|
        lines << "## 批次版本 #{version.id}（#{version.kind}）"
        lines << ""
        lines << "- 触发：#{version.trigger}"
        lines << "- 父版本：#{version.parent_id || "无（首期）"}"
        lines << "- 已确认新增合计：#{version.confirmed_total}"
        lines << "- 已确认组：#{version.confirmed_groups.map(&:group_key).join("、") || "无"}"
        lines << "- 待确认组：#{version.pending_group_keys.join("、") || "无"}"
        lines << "- 替换记录：#{version.replacements.size} 条"
        lines << "- 正文重读行数：#{version.stats["reread_total"] || 0}"
        version.groups.each do |group|
          lines << ""
          lines << "### 组 #{group.group_key} — #{group.status}"
          lines << ""
          lines << "| 事件号 | 班次 | 原读数 | 生效读数 | 增量 | 状态 | 基线来源 | 原件 | 原因 |"
          lines << "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"
          group.lines.each do |line|
            lines << "| #{line.event_no} | #{[line.shift_date, line.shift].compact.join("/")} | " \
                     "#{line.original_reading} | #{line.reading} | #{line.increment} | #{line.status} | " \
                     "#{line.baseline_kind}#{line.restart_id ? ":#{line.restart_id}" : ""} | " \
                     "#{line.source_label} | #{line.pending_reasons.join(";")} |"
          end
          group.issues.each { |issue| lines << "- 待确认：[#{issue.code}] #{issue.message}" }
        end
        lines << ""
      end
      File.write(File.join(out_dir, "SUMMARY.md"), lines.join("\n"), encoding: "utf-8")
    end

    def line_row(line)
      {
        "version_id" => line.version_id, "line_key" => line.line_key,
        "device_id" => line.device_id, "cycle_id" => line.cycle_id, "event_no" => line.event_no,
        "shift_date" => line.shift_date, "shift" => line.shift, "occurred_at" => line.occurred_at,
        "segment_index" => line.segment_index, "baseline_kind" => line.baseline_kind,
        "baseline_reading" => line.baseline_reading, "previous_reading" => line.previous_reading,
        "original_reading" => line.original_reading, "reading" => line.reading,
        "increment" => line.increment, "status" => line.status, "change" => line.change,
        "correction_id" => line.correction_id, "restart_id" => line.restart_id,
        "source_file" => line.source&.file, "source_row" => line.source&.row,
        "pending_reasons" => line.pending_reasons.join(";")
      }
    end
  end
end
