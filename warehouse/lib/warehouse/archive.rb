# frozen_string_literal: true

require "json"
require "digest"

require_relative "integration"
require_relative "reports"

module Warehouse
  # A portable archive of everything that was actually signed: report
  # documents, receipts, summaries and their receipts, plus a small index.
  # It contains no schema definitions and no adapter code, so a checker can
  # re-derive state without loading either generation's integration.
  module Archive
    module_function

    def export(disk, path)
      index = []
      %w[reports receipts withdrawals withdrawal_receipts summaries summary_receipts].each do |area|
        disk.glob("#{area}/").each do |relative|
          payload = disk.read(relative)
          index << {
            "area" => area,
            "name" => relative,
            "bytes" => disk.bytes(relative),
            "sha256" => Digest::SHA256.hexdigest(JSON.generate(payload))
          }
        end
      end

      archive = {
        "format" => "warehouse-signed-archive/v1",
        "index" => index.sort_by { |entry| entry["name"] },
        "documents" => index.to_h { |entry| [entry["name"], disk.read(entry["name"])] }
      }
      File.write(path, JSON.pretty_generate(archive))
      archive
    end

    # Re-check a signed gen2 report with only the archive. No Dry::Schema
    # processor for gen2 is defined here; only the plain JSON structure and
    # the evidence recorded at issue time are consulted.
    def recheck(archive, report_id, slot: nil)
      document = archive.fetch("documents").fetch("reports/#{report_id}.json") do
        return {"report_id" => report_id, "verdict" => "不能判定", "reason" => "归档中没有该报告"}
      end
      receipt = archive.fetch("documents")["receipts/#{report_id}.json"]
      cells = document["cells"]
      cells = cells.select { |cell| cell["slot"] == slot } if slot

      {
        "report_id" => report_id,
        "generation" => document["generation"],
        "day" => document["day"],
        "kind" => document["kind"],
        "receipt_present" => !receipt.nil?,
        "digest_match" => !!(receipt && receipt["report_digest"] == document["digest"]),
        "summary" => document["summary"],
        "cells" => cells.map do |cell|
          verdict = Reports.blank_verdict(cell)
          {
            "slot" => cell["slot"],
            "rendered" => cell["rendered"],
            "status" => cell["status"],
            "verdict" => verdict[:verdict],
            "meaning" => verdict[:meaning]
          }
        end
      }
    end

    # The same totals the report and receipt both carried at issue time.
    def quantities(archive, report_id)
      document = archive.fetch("documents")["reports/#{report_id}.json"]
      receipt = archive.fetch("documents")["receipts/#{report_id}.json"]
      return {"report_id" => report_id, "verdict" => "不能判定", "reason" => "归档中没有该报告"} unless document

      {
        "report_id" => report_id,
        "cells" => document["summary"]["cells"],
        "blank_cells" => document["summary"]["blank_cells"],
        "minutes_by_status" => document["summary"]["minutes_by_status"],
        "receipt_digest_matches" => !!(receipt && receipt["report_digest"] == document["digest"]),
        "verdict" => receipt && receipt["report_digest"] == document["digest"] ? "可判定" : "不能判定"
      }
    end
  end
end
