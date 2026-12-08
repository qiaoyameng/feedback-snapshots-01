# frozen_string_literal: true

require "json"
require "digest"

require_relative "projection"

module Warehouse
  # A signed report renders a grid. "裁列" is a presentation policy: some
  # status columns are trimmed out of the printed grid, so their cells look
  # blank. The *evidence* for those cells is still stored, which is what
  # makes the two blanks distinguishable after the fact.
  module Reports
    module_function

    def digest(cells)
      Digest::SHA256.hexdigest(
        cells.sort_by { |cell| [cell["slot"], cell["day"]] }.join("\0")
      )
    end

    def render_cell(slot, day, projection, trimmed: true, trim_statuses: [])
      segments = projection["segments"]
      hidden = segments.select { |segment| trim_statuses.include?(segment["status"]) }
      visible = segments.reject do |segment|
        segment["status"] == Projection::DEFAULT_BASE ||
          trim_statuses.include?(segment["status"])
      end

      evidence =
        if segments.empty?
          {
            "kind" => "no_data",
            "decidable" => false,
            "reason" => "该货位当天没有任何来源，无法判断是沿用还是漏记"
          }
        elsif hidden.empty? && visible.empty?
          {
            "kind" => "empty_default",
            "decidable" => true,
            "recorded_status" => Projection::DEFAULT_BASE,
            "statuses" => [Projection::DEFAULT_BASE]
          }
        else
          {
            "kind" => "trimmed_columns",
            "decidable" => true,
            "trimmed" => option_labels(hidden),
            "visible" => option_labels(visible),
            "recorded_statuses" => (hidden + visible).map { |segment| segment["status"] }.uniq,
            "sources" => (hidden + visible).flat_map { |segment| segment["sources"] }
          }
        end

      {
        "slot" => slot,
        "day" => day,
        "segments" => segments,
        "status" => projection["status"],
        "minutes_by_status" => projection["minutes_by_status"],
        "rendered" => visible.empty? ? "" : option_labels(visible).join(";"),
        "trimmed" => visible.empty?,
        "evidence" => evidence
      }
    end

    def option_labels(segments)
      segments.map { |segment| "#{segment["from_label"]}-#{segment["to_label"]}=#{segment["status"]}" }
    end

    # A blank cell is decidable only when the issue-time evidence is present.
    # A blank without evidence could be a trimmed 待核 or a trimmed 停用, so
    # it is "不能判定" even though the bytes are identical to a decidable one.
    def blank_verdict(cell)
      evidence = cell["evidence"]
      rendered_blank = cell["rendered"].to_s.empty?

      if !rendered_blank
        return {blank: false, verdict: "可判定", meaning: cell["status"]}
      end

      unless evidence.is_a?(Hash) && !evidence.empty?
        return {blank: true, verdict: "不能判定", meaning: nil}
      end

      case evidence["kind"]
      when "empty_default"
        {blank: true, verdict: "可判定", meaning: evidence["recorded_status"] || Projection::DEFAULT_BASE}
      when "trimmed_columns"
        {
          blank: true,
          verdict: "可判定",
          meaning: (evidence["recorded_statuses"] || []).join(","),
          evidence: evidence
        }
      when "no_data"
        {blank: true, verdict: "不能判定", meaning: nil}
      else
        {blank: true, verdict: "不能判定", meaning: nil}
      end
    end

    def blank_kind(cell)
      return :populated unless cell["rendered"].to_s.empty?

      evidence = cell["evidence"]
      return :unknown_blank unless evidence.is_a?(Hash) && !evidence.empty?

      case evidence["kind"]
      when "empty_default", "trimmed_columns" then :defined_blank
      else :unknown_blank
      end
    end
  end
end
