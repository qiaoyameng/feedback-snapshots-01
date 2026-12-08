# frozen_string_literal: true

require "json"

require_relative "tmp"
require_relative "service"
require_relative "reader"
require_relative "scenario"
require_relative "catalog"

module Warehouse
  # Reproduces the two crash windows and asks the restart reader what is
  # visible. A restart is a fresh Disk over the same root; nothing in memory
  # survives.
  module Scenarios
    module_function

    DAY = "2026-11-05"

    def seed_events
      [
        [GEN1, {"event_id" => "seed-g1", "slot" => 300, "day" => DAY,
                "begin" => "10:00", "end" => "10:30", "state" => "停用",
                "source_seq" => 1, "revision" => 1}],
        [GEN2, {"event_id" => "seed-g2", "slot_id" => 300,
                "effective_date" => DAY,
                "window" => {"from" => "10:00", "to" => "10:30"},
                "status" => "停用", "source_seq" => 2, "revision" => 1}]
      ]
    end

    def expected_id(generation, day, kind, issued_at)
      "#{generation}-#{day}-#{kind}-#{issued_at.gsub(/[^0-9]/, "")}"
    end

    def root(name)
      File.join(Tmp.base, name)
    end

    # Issues one gen1 and one gen2 report, interrupted at `phase`.
    def issue_rows(phase)
      seed_events.map do |generation, raw|
        name = "interrupt-issue-#{phase.split('/').last}-#{generation}"
        disk = Disk.new(Tmp.root(name))
        service = Service.new(disk)
        service.ingest(generation, raw)
        report_id = expected_id(generation, DAY, "full", Scenario.at(23, 0))

        interrupted = false
        begin
          service.issue(generation: generation, day: DAY, slots: [300],
            issued_at: Scenario.at(23, 0), interrupt: phase)
        rescue Interrupt => error
          interrupted = true
          report_id = expected_id(generation, DAY, "full", Scenario.at(23, 0)) if error.phase == phase
        end

        restart = Disk.new(root(name))
        row = {
          "phase" => phase,
          "generation" => generation,
          "report_id" => report_id,
          "interrupted" => interrupted,
          "journal" => Reader.journal(restart),
          "files" => Reader.files(restart),
          "status" => Reader.report_status(restart, report_id),
          "visible_complete" => Reader.visible_after_interrupt(restart)["complete"],
          "policy" => policy_for(phase)
        }
        row
      end
    end

    def policy_for(phase)
      case phase
      when "issue/after-journal"
        "日志已记下将要签发；正文与回执都未落盘。重启只能看到意图，不能当作已签发。"
      when "issue/after-report"
        "正文已落盘，回执缺失。正文可读，但摘要未被回执确认，当前状态与数量不能判定。"
      when "issue/after-receipt"
        "正文与回执均已落盘，仅日志残留。重启可判定，日志是幂等恢复提示。"
      else
        "未知中断点。"
      end
    end

    def summary_rows(phase)
      name = "interrupt-summary-#{phase.split('/').last}"
      disk = Disk.new(Tmp.root(name))
      service = Service.new(disk)
      seed_events.each { |generation, raw| service.ingest(generation, raw) }

      gen1 = service.issue(generation: GEN1, day: DAY, slots: [300],
        issued_at: Scenario.at(23, 0))
      gen2 = service.issue(generation: GEN2, day: DAY, slots: [300],
        issued_at: Scenario.at(23, 0))

      interrupted = false
      begin
        service.write_summary(day: DAY, issued_at: Scenario.at(23, 15),
          reports: [gen1[:report], gen2[:report]], interrupt: phase)
      rescue Interrupt
        interrupted = true
      end

      restart = Disk.new(root(name))
      journal = Reader.journal(restart)
      summary = Reader.summary(restart, DAY)
      receipt = Reader.summary_receipt(restart, DAY)
      verdict =
        if summary && receipt && receipt["summary_digest"] == summary["digest"]
          "汇总与回执均在且摘要一致，可判定"
        elsif summary
          "仅汇总正文，缺回执，不能判定"
        elsif receipt
          "仅汇总回执，缺正文，不能判定"
        else
          "正文与回执都不可见，不能判定"
        end

      [{
        "phase" => phase,
        "interrupted" => interrupted,
        "journal" => journal,
        "summary_present" => !summary.nil?,
        "receipt_present" => !receipt.nil?,
        "digest_match" => !!(summary && receipt && receipt["summary_digest"] == summary["digest"]),
        "verdict" => verdict,
        "files" => Reader.files(restart)
      }]
    end

    def withdrawal_rows(phase)
      name = "interrupt-withdrawal-#{phase.split('/').last}"
      disk = Disk.new(Tmp.root(name))
      service = Service.new(disk)
      seed_events.each { |generation, raw| service.ingest(generation, raw) }
      service.issue(generation: GEN1, day: DAY, slots: [300], issued_at: Scenario.at(23, 0))
      service.issue(generation: GEN2, day: DAY, slots: [300], issued_at: Scenario.at(23, 0))
      withdrawal = service.withdraw(
        "withdrawal_id" => "w-300", "day" => DAY,
        "from" => "10:00", "to" => "10:05",
        "slots" => [300], "generations" => [GEN1, GEN2],
        "signed_at" => Scenario.at(23, 20),
        "reason" => "partial window", "source_seq" => 9
      )

      interrupted = false
      begin
        service.write_withdrawal(
          day: DAY, issued_at: Scenario.at(23, 20),
          withdrawal: withdrawal,
          affected: [{"slot" => 300, "generation" => GEN1, "window" => ["10:00", "10:05"]}],
          interrupt: phase
        )
      rescue Interrupt
        interrupted = true
      end

      restart = Disk.new(root(name))
      id = "w-300"
      status = Reader.withdrawal_status(restart, id)
      {
        "phase" => phase,
        "interrupted" => interrupted,
        "journal" => Reader.journal(restart),
        "status" => status,
        "files" => Reader.files(restart),
        "policy" =>
          case status["verdict"]
          when "可判定"
            "撤回正文与回执齐全，摘要一致；可据此重开受影响时段。"
          else
            "撤回正文或回执缺失；不得据未闭合的撤回改写两代历史，撤回只算意图。"
          end
      }.then { |row| [row] }
    end

    # 60,000 slots over 30 days; a single slot changes a 10-minute window on
    # one day. Reads touch one shard, not the whole month.
    def scale_case
      root = Tmp.root("scale")
      started = Process.clock_gettime(Process::CLOCK_MONOTONIC)
      catalog = Catalog.build(root)
      build_seconds = Process.clock_gettime(Process::CLOCK_MONOTONIC) - started

      slot = 41_337
      before = Catalog.incremental_read(root, day: DAY, slot: slot)
      before_grid = Catalog.project_day(root, DAY, slot)
      catalog_after_append = Catalog.append_day(root, DAY, slot: slot,
        window: [600, 610], status: "待核")

      started = Process.clock_gettime(Process::CLOCK_MONOTONIC)
      after = Catalog.incremental_read(root, day: DAY, slot: slot)
      incremental_seconds = Process.clock_gettime(Process::CLOCK_MONOTONIC) - started

      started = Process.clock_gettime(Process::CLOCK_MONOTONIC)
      month = Catalog.month_read(root)
      month_seconds = Process.clock_gettime(Process::CLOCK_MONOTONIC) - started

      # Isolation check on a separate copy: append the same change and count
      # how many other slots' grids move.
      rerendered = Catalog.rerendered_incorrectly?(Tmp.root("scale-isolation"), DAY,
        changed_slot: slot, window: [600, 610])

      one_shard = Partitions.read_shard(root, kind: "events", day: DAY, generation: GEN1).last
      ratio = after[:bytes].to_f / month[:bytes]
      {
        "slots" => catalog["slots"],
        "days" => catalog["days"].length,
        "build_seconds" => build_seconds.round(2),
        "changed_slot" => slot,
        "changed_window" => ["10:00", "10:10"],
        "changed_status" => "待核",
        "records_before" => before[:records],
        "records_after" => after[:records],
        "kept_before" => before[:kept],
        "kept_after" => after[:kept],
        "grid_before" => before_grid,
        "rendered_after" => Catalog.project_day(root, DAY, slot),
        "other_slots_rerendered" => rerendered["changed_other_slots"],
        "shard_bytes" => one_shard,
        "incremental_bytes" => after[:bytes],
        "incremental_seconds" => incremental_seconds.round(4),
        "month_bytes" => month[:bytes],
        "month_records" => month[:records],
        "month_files" => month[:files],
        "month_seconds" => month_seconds.round(4),
        "month_replay_multiple" => (month[:bytes].to_f / after[:bytes]).round(2),
        "read_ratio" => (ratio * 100).round(2),
        "below_one_tenth" => ratio < 0.1,
        "shard_rewritten" => catalog_after_append,
        "files_written" => 1
      }
    end
  end
end
