# frozen_string_literal: true

require "json"

require_relative "tmp"
require_relative "service"
require_relative "reader"
require_relative "scenario"
require_relative "catalog"

module Warehouse
  # The paired demonstration the terminal command prints.
  #
  # "trim_blank"  — two blanks in two signed reports, one decidable and one
  #                 not, even though the rendered bytes are identical.
  # "two_generations" — the same day read through gen1 Params, gen2 JSON, and
  #                 the naive merge that regressed 停用 back to 待核.
  # "withdrawal" — a partial-time withdrawal leaves the rest of the cell
  #                 untouched.
  module Judge
    module_function

    def blank_case
      disk = Disk.new(Tmp.root("blanks"))
      service = Service.new(disk)

      # Slot 201 records 待核 through the old Params empty-string path.
      service.ingest(GEN1, {
        "event_id" => "blank-g1-wait", "slot" => 201, "day" => "2026-11-05",
        "begin" => "10:00", "end" => "10:30", "state" => "",
        "source_seq" => 1, "revision" => 1
      })
      # Slot 202 records 停用 explicitly.
      service.ingest(GEN1, {
        "event_id" => "blank-g1-stop", "slot" => 202, "day" => "2026-11-05",
        "begin" => "10:00", "end" => "10:30", "state" => "停用",
        "source_seq" => 2, "revision" => 1
      })

      # Two signed reports, each trimming the column that its own cell holds.
      # Both cells render blank, but each keeps the evidence of which status
      # was trimmed out.
      trim_wait = service.issue(
        generation: GEN1, day: "2026-11-05", slots: [201],
        issued_at: Scenario.at(23, 0), trim_statuses: ["待核"], kind: "trim-wait"
      )
      trim_stop = service.issue(
        generation: GEN1, day: "2026-11-05", slots: [202],
        issued_at: Scenario.at(23, 5), trim_statuses: ["停用"], kind: "trim-stop"
      )

      trim_wait_cell = trim_wait[:report]["cells"].first
      trim_stop_cell = trim_stop[:report]["cells"].first

      # A historical report cell that only kept the rendered grid, not the
      # evidence blob. The bytes are identical to the two trimmed blanks.
      orphan = Schemas.read(Schemas.cell, {
        "slot" => 203,
        "day" => "2026-11-05",
        "segments" => [],
        "status" => nil,
        "minutes_by_status" => {},
        "rendered" => "",
        "trimmed" => true,
        "evidence" => nil
      }, "orphan cell")

      {
        "trim_wait" => {
          "report_id" => trim_wait[:report_id],
          "rendered" => trim_wait_cell["rendered"],
          "verdict" => Reports.blank_verdict(trim_wait_cell),
          "recorded_statuses" => trim_wait_cell.dig("evidence", "recorded_statuses")
        },
        "trim_stop" => {
          "report_id" => trim_stop[:report_id],
          "rendered" => trim_stop_cell["rendered"],
          "verdict" => Reports.blank_verdict(trim_stop_cell),
          "recorded_statuses" => trim_stop_cell.dig("evidence", "recorded_statuses")
        },
        "lost_evidence" => {
          "rendered" => orphan["rendered"],
          "verdict" => Reports.blank_verdict(orphan)
        },
        "same_bytes" =>
          trim_wait_cell["rendered"] == trim_stop_cell["rendered"] &&
          trim_wait_cell["rendered"] == orphan["rendered"],
        "distinguishable" =>
          Reports.blank_verdict(trim_wait_cell)[:verdict] == "可判定" &&
          Reports.blank_verdict(trim_stop_cell)[:verdict] == "可判定" &&
          Reports.blank_verdict(orphan)[:verdict] == "不能判定",
        "conclusion" =>
          "空白在版面上相同，但只有保留签发证据的格子给出状态与来源；无证据的格子只能判为不能判定"
      }
    end

    # The exact regression: after a late gen1 event and a report-only
    # re-delivery, the naive merge changes an issued 停用 back to 待核 and
    # then a partial withdrawal rewrites both histories.
    def history_case
      disk = Disk.new(Tmp.root("history"))
      built = Scenario.build(disk)
      service = built[:service]

      {
        "day" => Scenario::DAY,
        "slot_keep" => Scenario::SLOT_KEEP,
        "slot_blank" => Scenario::SLOT_BLANK,
        "generation_readings" => {
          "gen1" => {
            "correct" => reading(service.projection(GEN1, Scenario::DAY, Scenario::SLOT_KEEP)),
            "late_event_visible_at_10_05" =>
              reading(service.projection(GEN1, Scenario::DAY, Scenario::SLOT_BLANK, as_of: 605))
          },
          "gen2" => {
            "correct" => reading(service.projection(GEN2, Scenario::DAY, Scenario::SLOT_KEEP)),
            "late_event_invisible" =>
              reading(service.projection(GEN2, Scenario::DAY, Scenario::SLOT_BLANK, as_of: 605))
          }
        },
        "naive_merge" => {
          "slot_100" => reading(service.naive_projection(Scenario::DAY, Scenario::SLOT_KEEP)),
          "slot_101" => reading(service.naive_projection(Scenario::DAY, Scenario::SLOT_BLANK))
        },
        "withdrawal" => withdrawal_summary(built[:withdrawal]),
        "signed_reports" => {
          "gen1" => built[:gen1_report][:report_id],
          "gen2" => built[:gen2_report][:report_id]
        },
        # What the two generations actually persisted, read back from disk
        # through Reader (not from this process's ledger).
        "persisted" => persisted_view(built[:gen1_report][:report_id], built[:gen2_report][:report_id])
      }
    end

    # The three-way comparison the requirement asks for: state visible at
    # the interruption, state now, and the part that cannot be decided.
    def persisted_view(gen1_id, gen2_id)
      disk = Disk.new(File.join(Tmp.base, "history"))
      {
        "gen1_report" => persisted_cell(disk, gen1_id),
        "gen2_report" => persisted_cell(disk, gen2_id),
        "gen1_status" => Reader.report_status(disk, gen1_id),
        "gen2_status" => Reader.report_status(disk, gen2_id)
      }
    end

    def persisted_cell(disk, report_id)
      report = Reader.report(disk, report_id)
      cell = report["cells"].find { |candidate| candidate["slot"] == Scenario::SLOT_KEEP }
      {
        "report_id" => report_id,
        "generation" => report["generation"],
        "rendered" => cell["rendered"],
        "status_now" => cell["status"],
        "verdict" => Reports.blank_verdict(cell)[:verdict]
      }
    end

    def withdrawal_summary(withdrawal)
      {
        "id" => withdrawal["event_id"],
        "window" => [Clock.label(withdrawal["window"][0]), Clock.label(withdrawal["window"][1])],
        "slot_100_after" => [
          ["00:00", "10:15", "启用"],
          ["10:15", "10:30", "停用"],
          ["10:30", "24:00", "启用"]
        ]
      }
    end

    def reading(projection)
      {
        "status" => projection["status"],
        "segments" => projection["segments"].map do |segment|
          [segment["from_label"], segment["to_label"], segment["status"]]
        end,
        "minutes_by_status" => projection["minutes_by_status"].sort.to_h
      }
    end
  end
end
