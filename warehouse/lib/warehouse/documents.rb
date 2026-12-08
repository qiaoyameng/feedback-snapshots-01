# frozen_string_literal: true

require "json"
require "digest"

require_relative "disk"
require_relative "schemas"

module Warehouse
  # The issued document is the unit of evidence. Every report carries its own
  # cells and the per-cell evidence captured at issue time; a receipt carries
  # the report digest. Nothing here depends on the live event stream.
  module Documents
    module_function

    def report!(disk, generation:, day:, cells:, issued_at:, kind: "full", supersedes: nil,
                withdrawal_id: nil, affected_window: nil, source_watermark: 0, note: nil)
      summary = summarize(cells)
      report_id = "#{generation}-#{day}-#{kind}-#{issued_at.gsub(/[^0-9]/, "")}"
      report = Schemas.read(Schemas.signed_report, {
        "report_id" => report_id,
        "day" => day,
        "generation" => generation,
        "issued_at" => issued_at,
        "source_watermark" => source_watermark,
        "kind" => kind,
        "supersedes" => supersedes,
        "withdrawal_id" => withdrawal_id,
        "affected_window" => affected_window,
        "cells" => cells,
        "summary" => summary,
        "digest" => digest(cells)
      }, "report #{report_id}")

      receipt = Schemas.read(Schemas.receipt, {
        "report_id" => report_id,
        "generation" => generation,
        "day" => day,
        "issued_at" => issued_at,
        "report_digest" => report["digest"],
        "summary" => summary,
        "note" => note
      }, "receipt #{report_id}")

      {report_id: report_id, report: report, receipt: receipt}
    end

    def digest(cells)
      Digest::SHA256.hexdigest(
        JSON.generate(cells.sort_by { |cell| cell["slot"] }.map { |cell| cell.values_at("slot", "day", "rendered", "status") })
      )
    end

    def summarize(cells)
      minutes = Hash.new(0)
      cells.each do |cell|
        (cell["minutes_by_status"] || {}).each { |status, count| minutes[status] += count }
      end
      {
        "cells" => cells.length,
        "blank_cells" => cells.count { |cell| cell["rendered"].to_s.empty? },
        "minutes_by_status" => minutes.sort.to_h
      }
    end

    def withdrawal_point(cells:, eligible_slots:)
      eligible = cells.select { |cell| eligible_slots.include?(cell["slot"]) }
      {
        "eligible_slots" => eligible.map { |cell| cell["slot"] },
        "eligible_cells" => eligible.length,
        "total_cells" => cells.length
      }
    end
  end
end
