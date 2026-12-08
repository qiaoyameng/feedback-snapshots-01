# frozen_string_literal: true

require "json"

module Backfill
  # Fully independent reconciliation. Replays the raw journal from byte zero
  # with its own reader and its own transaction tables — it never trusts the
  # checkpoint manifest, the recovery index, or the job log. This is the
  # ground truth the diagnostic is checked against, and its read count is
  # the yardstick for the diagnostic's one-tenth read budget.
  class FullReconciliation
    attr_reader :reads, :classification

    def initialize(data_log_path:, signed_materials:)
      @data_log_path = data_log_path
      @materials = signed_materials
      @reads = 0
      @classification = {}
    end

    def run
      staged = Hash.new { |h, k| h[k] = [] }
      live = {}
      receipts = {}

      File.foreach(@data_log_path) do |line|
        entry = begin
          JSON.parse(line, symbolize_names: true)
        rescue JSON::ParserError
          next # torn tail
        end
        @reads += 1
        case entry[:t]
        when "rec"
          staged[entry[:tx]] << entry
        when "com"
          staged.delete(entry[:tx]).each { |rec| live[rec[:reg]] = rec }
        when "rbk"
          entry[:regs].each do |reg|
            current = live[reg]
            live.delete(reg) if current && current[:tx] == entry[:tx]
          end
        when "rcp"
          receipts[[entry[:tx], entry[:reg]]] = true
        end
      end

      @materials.each do |reg, material|
        rec = live[reg]
        @classification[reg] =
          if rec.nil?
            :reprocess
          elsif rec[:ph] != material[:content_hash]
            :reprocess
          elsif !receipts[[rec[:tx], reg]]
            :pending
          else
            :effective
          end
      end
      self
    end
  end
end
