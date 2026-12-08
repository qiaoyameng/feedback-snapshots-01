# frozen_string_literal: true

require "json"

module Warehouse
  class Interrupt < StandardError
    attr_reader :phase

    def initialize(phase)
      @phase = phase
      super("interrupted at #{phase}")
    end
  end

  # Reader that only consults on-disk artefacts. It deliberately does not
  # receive a Service instance: a restarting process has a disk and nothing
  # else.
  module Reader
    module_function

    def files(disk)
      {
        "reports" => disk.names("reports/"),
        "receipts" => disk.names("receipts/"),
        "summaries" => disk.names("summaries/"),
        "summary_receipts" => disk.names("summary_receipts/"),
        "withdrawals" => disk.names("withdrawals/"),
        "withdrawal_receipts" => disk.names("withdrawal_receipts/"),
        "journal" => disk.exist?("journal.json") ? ["journal.json"] : []
      }.transform_values(&:sort)
    end

    def journal(disk)
      disk.exist?("journal.json") ? disk.read("journal.json") : nil
    end

    def report(disk, report_id)
      relative = "reports/#{report_id}.json"
      disk.exist?(relative) ? Schemas.read(Schemas.signed_report, disk.read(relative), "report #{report_id}") : nil
    end

    def receipt(disk, report_id)
      relative = "receipts/#{report_id}.json"
      disk.exist?(relative) ? Schemas.read(Schemas.receipt, disk.read(relative), "receipt #{report_id}") : nil
    end

    def summary(disk, day)
      relative = "summaries/#{day}.json"
      disk.exist?(relative) ? Schemas.read(Schemas.day_summary, disk.read(relative), "summary #{day}") : nil
    end

    def summary_receipt(disk, day)
      relative = "summary_receipts/#{day}.json"
      disk.exist?(relative) ? Schemas.read(Schemas.summary_receipt, disk.read(relative), "summary receipt #{day}") : nil
    end

    def reports(disk, generation: nil, day: nil)
      disk.names("reports/").filter_map do |name|
        id = name.delete_suffix(".json")
        report = report(disk, id)
        next unless report
        next unless generation.nil? || report["generation"] == generation
        next unless day.nil? || report["day"] == day

        report
      end
    end

    # Evidence status of one report id:
    # * 完整签发: report + receipt agree on digest
    # * 只签发未回执: report exists, no receipt -> current state not verifiable
    # * 只有回执: receipt exists, no report -> content not verifiable
    # * 不能判定: neither
    def report_status(disk, report_id)
      report = report(disk, report_id)
      receipt = receipt(disk, report_id)
      digest_ok = !!(report && receipt && report["digest"] == receipt["report_digest"])
      {
        "report_id" => report_id,
        "report_present" => !report.nil?,
        "receipt_present" => !receipt.nil?,
        "digest_match" => digest_ok,
        "verdict" =>
          if report && receipt && digest_ok
            "可判定"
          else
            "不能判定"
          end,
        "reason" =>
          if report.nil? && receipt.nil?
            "报告和回执都不存在"
          elsif report.nil?
            "只有回执，没有报告正文"
          elsif receipt.nil?
            "只有报告正文，没有回执"
          elsif !digest_ok
            "回执摘要与报告正文不一致"
          else
            nil
          end
      }
    end

    # What was visible at the interruption: only complete (report + matching
    # receipt) pairs can be *read back* as issued. A report with no receipt is
    # visible as bytes but is not a verifiable issued state.
    def visible_after_interrupt(disk)
      statuses = disk.names("reports/").map { |name| report_status(disk, name.delete_suffix(".json")) }
      {
        "journal" => journal(disk),
        "files" => files(disk),
        "reports" => statuses,
        "complete" => statuses.select { |status| status["verdict"] == "可判定" }.map { |status| status["report_id"] },
        "incomplete" => statuses.reject { |status| status["verdict"] == "可判定" }.map { |status| status["report_id"] }
      }
    end

    # Re-evaluate a signed gen2 document without loading the gen2 integration.
    # This is exactly the requirement: issued state and quantities remain
    # checkable from their original evidence.
    def withdrawal(disk, withdrawal_id)
      relative = "withdrawals/#{withdrawal_id}.json"
      disk.exist?(relative) ? Schemas.read(Schemas.withdrawal_document, disk.read(relative), "withdrawal #{withdrawal_id}") : nil
    end

    def withdrawal_receipt(disk, withdrawal_id)
      relative = "withdrawal_receipts/#{withdrawal_id}.json"
      disk.exist?(relative) ? Schemas.read(Schemas.withdrawal_receipt, disk.read(relative), "withdrawal receipt #{withdrawal_id}") : nil
    end

    def withdrawal_status(disk, withdrawal_id)
      document = withdrawal(disk, withdrawal_id)
      receipt = withdrawal_receipt(disk, withdrawal_id)
      ok = !!(document && receipt && document["digest"] == receipt["digest"])
      {
        "withdrawal_id" => withdrawal_id,
        "document_present" => !document.nil?,
        "receipt_present" => !receipt.nil?,
        "digest_match" => ok,
        "verdict" => ok ? "可判定" : "不能判定",
        "affected" => document && document["affected"]
      }
    end

    def recheck_from_report(disk, report_id, slot: nil)
      report = report(disk, report_id)
      receipt = receipt(disk, report_id)
      raise ArgumentError, "report #{report_id} missing" unless report

      cells = slot ? report["cells"].select { |cell| cell["slot"] == slot } : report["cells"]
      cell_verdicts = cells.map do |cell|
        blank = Reports.blank_verdict(cell)
        {
          "slot" => cell["slot"],
          "rendered" => cell["rendered"],
          "status" => cell["status"],
          "blank" => blank[:blank],
          "verdict" => blank[:verdict],
          "meaning" => blank[:meaning]
        }
      end
      {
        "report_id" => report_id,
        "generation" => report["generation"],
        "day" => report["day"],
        "kind" => report["kind"],
        "digest_ok" => !!(receipt && receipt["report_digest"] == report["digest"]),
        "receipt_present" => !receipt.nil?,
        "summary" => report["summary"],
        "cells" => cell_verdicts,
        "blank_cells" => cell_verdicts.count { |cell| cell["blank"] },
        "decidable_blank" => cell_verdicts.count { |cell| cell["blank"] && cell["verdict"] == "可判定" },
        "unknown_blank" => cell_verdicts.count { |cell| cell["blank"] && cell["verdict"] == "不能判定" }
      }
    end
  end
end
