# frozen_string_literal: true

require "json"
require "digest"

require_relative "disk"
require_relative "documents"
require_relative "events"
require_relative "projection"
require_relative "reports"
require_relative "schemas"
require_relative "integration"

module Warehouse
  # Orchestrates issue / withdraw / summary with two crash windows each:
  # after the journal intent, before the receipts. A crash leaves the files
  # that were already written, nothing is rolled back.
  class Service
    attr_reader :disk, :ledger

    def initialize(disk)
      @disk = disk
      @ledger = {}
    end

    def ingest(generation, raw)
      event =
        case generation
        when GEN1
          Events.gen1(raw, received_seq: next_seq)
        when GEN2
          unless Integration.gen2?
            raise NotImplementedError, "gen2 integration is not loaded"
          end
          Gen2Integration.gen2(raw, received_seq: next_seq)
        else
          raise ArgumentError, "unknown generation #{generation}"
        end
      stream(generation, event["day"], event["slot"]) << event
      event
    end

    def ingest_report_only(raw)
      unless Integration.gen2?
        raise NotImplementedError, "gen2 integration is not loaded"
      end
      event = Gen2Integration.report_only(raw, received_seq: next_seq)
      stream(GEN2, event["day"], event["slot"]) << event
      event
    end

    def withdraw(raw)
      withdrawal = Events.withdrawal(raw, received_seq: next_seq)
      (@withdrawals ||= []) << withdrawal
      withdrawal
    end

    def stream(generation, day, slot)
      @ledger[[generation, day, slot]] ||= []
    end

    def next_seq
      @seq = @seq.to_i + 1
    end

    def retractions(generation, day, slot)
      (@withdrawals || []).select do |withdrawal|
        withdrawal["day"] == day &&
          withdrawal["slots"].include?(slot) &&
          withdrawal["generations"].include?(generation)
      end
    end

    def projection(generation, day, slot, as_of: 720)
      Projection.project(stream(generation, day, slot), as_of: as_of,
        retractions: retractions(generation, day, slot))
    end

    def naive_projection(day, slot, as_of: 720)
      Projection.naive(stream(GEN1, day, slot) + stream(GEN2, day, slot), as_of: as_of)
    end

    def cell(generation, day, slot, trimmed: true, trim_statuses: [], as_of: 720)
      Schemas.read(Schemas.cell,
        Reports.render_cell(slot, day, projection(generation, day, slot, as_of: as_of),
          trimmed: trimmed, trim_statuses: trim_statuses),
        "cell")
    end

    # Issue a report. `interrupt` names a phase at which to raise after the
    # corresponding write, leaving the on-disk state exactly as a restart
    # would find it.
    def issue(generation:, day:, slots:, issued_at:, kind: "full", supersedes: nil,
              withdrawal_id: nil, affected_window: nil, trimmed: true, trim_statuses: [], interrupt: nil)
      cells = slots.map { |slot| cell(generation, day, slot, trimmed: trimmed, trim_statuses: trim_statuses) }
      report_id = "#{generation}-#{day}-#{kind}-#{issued_at.gsub(/[^0-9]/, "")}"
      document = Documents.report!(disk, generation: generation, day: day, cells: cells,
        issued_at: issued_at, kind: kind, supersedes: supersedes,
        withdrawal_id: withdrawal_id, affected_window: affected_window,
        source_watermark: @seq.to_i)

      disk.write("journal.json", {
        "operation" => "issue",
        "phase" => "prepared",
        "report_id" => report_id,
        "generation" => generation,
        "day" => day,
        "digest" => document[:report]["digest"]
      })
      raise Interrupt.new("issue/after-journal") if interrupt == "issue/after-journal"

      disk.write("reports/#{report_id}.json", document[:report])
      raise Interrupt.new("issue/after-report") if interrupt == "issue/after-report"

      disk.write("receipts/#{report_id}.json", document[:receipt])
      raise Interrupt.new("issue/after-receipt") if interrupt == "issue/after-receipt"
      disk.delete("journal.json")
      document
    end

    def write_summary(day:, issued_at:, reports:, interrupt: nil)
      generations = reports.map { |report| report["generation"] }.uniq.sort
      report_ids = reports.map { |report| report["report_id"] }.sort
      summary = Hash.new(0)
      reports.each do |report|
        report["summary"]["minutes_by_status"].each { |status, minutes| summary[status] += minutes }
      end
      digest = Digest::SHA256.hexdigest(JSON.generate([day, generations, report_ids, summary.sort_by { |key, _| key }]))
      document = Schemas.read(Schemas.day_summary, {
        "day" => day,
        "generation" => generations.first,
        "issued_at" => issued_at,
        "report_ids" => report_ids,
        "summary" => summary.sort_by { |key, _| key }.to_h,
        "digest" => digest
      }, "day summary")

      disk.write("journal.json", {
        "operation" => "summary",
        "phase" => "prepared",
        "day" => day,
        "digest" => digest
      })
      raise Interrupt.new("summary/after-journal") if interrupt == "summary/after-journal"

      disk.write("summaries/#{day}.json", document)
      raise Interrupt.new("summary/after-summary") if interrupt == "summary/after-summary"

      disk.write("summary_receipts/#{day}.json", Schemas.read(Schemas.summary_receipt, {
        "day" => day,
        "issued_at" => issued_at,
        "generations" => generations,
        "summary_digest" => digest,
        "report_ids" => report_ids,
        "note" => nil
      }, "summary receipt"))
      raise Interrupt.new("summary/after-receipt") if interrupt == "summary/after-receipt"
      disk.delete("journal.json")
      document
    end

    # A withdrawal is itself a signed document with a receipt. Its own write
    # has the same two crash windows as a report.
    def write_withdrawal(day:, issued_at:, withdrawal:, affected:, interrupt: nil)
      digest = Digest::SHA256.hexdigest(JSON.generate([withdrawal["event_id"], withdrawal["window"], affected]))
      summary = {
        "days" => 1,
        "affected_cells" => affected.length
      }
      document = Schemas.read(Schemas.withdrawal_document, {
        "withdrawal_id" => withdrawal["event_id"],
        "day" => day,
        "from" => Clock.label(withdrawal["window"][0]),
        "to" => Clock.label(withdrawal["window"][1]),
        "slots" => withdrawal["slots"],
        "generations" => withdrawal["generations"],
        "issued_at" => issued_at,
        "reason" => withdrawal["reason"],
        "source_seq" => withdrawal["source_seq"],
        "affected" => affected,
        "summary" => summary,
        "digest" => digest
      }, "withdrawal document")

      disk.write("journal.json", {
        "operation" => "withdrawal",
        "phase" => "prepared",
        "withdrawal_id" => withdrawal["event_id"],
        "digest" => digest
      })
      raise Interrupt.new("withdrawal/after-journal") if interrupt == "withdrawal/after-journal"

      disk.write("withdrawals/#{withdrawal["event_id"]}.json", document)
      raise Interrupt.new("withdrawal/after-document") if interrupt == "withdrawal/after-document"

      disk.write("withdrawal_receipts/#{withdrawal["event_id"]}.json", Schemas.read(Schemas.withdrawal_receipt, {
        "withdrawal_id" => withdrawal["event_id"],
        "issued_at" => issued_at,
        "affected" => affected,
        "summary" => summary,
        "digest" => digest
      }, "withdrawal receipt"))
      raise Interrupt.new("withdrawal/after-receipt") if interrupt == "withdrawal/after-receipt"
      disk.delete("journal.json")
      document
    end
  end
end
