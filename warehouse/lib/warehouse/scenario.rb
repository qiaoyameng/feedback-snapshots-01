# frozen_string_literal: true

require_relative "service"
require_relative "reader"

module Warehouse
  # The scripted 2026-11-05 day that reproduces the reported sequence:
  # 1. gen1 signed report for slot 100 and slot 101
  # 2. gen2 signed report for the same day
  # 3. a late gen1 event and a report-only re-delivery
  # 4. a naive merge that turns 停用 back into 待核
  # 5. a partial withdrawal that only covers part of the day
  # 6. both generations' histories are re-written
  module Scenario
    DAY = "2026-11-05"
    SLOT_KEEP = 100
    SLOT_BLANK = 101
    TZ = "+08:00"

    module_function

    def at(hour, minute = 0)
      format("2026-11-05T%02d:%02d:00%s", hour, minute, TZ)
    end

    def events_gen1
      [
        {"event_id" => "g1-a", "slot" => SLOT_KEEP, "day" => DAY,
         "begin" => "10:00", "end" => "10:30", "state" => "停用",
         "source_seq" => 1, "revision" => 1},
        {"event_id" => "g1-b", "slot" => SLOT_BLANK, "day" => DAY,
         "begin" => "10:00", "end" => "10:30", "state" => "",
         "source_seq" => 2, "revision" => 1}
      ]
    end

    def events_gen2
      [
        {"event_id" => "g2-a", "slot_id" => SLOT_KEEP, "effective_date" => DAY,
         "window" => {"from" => "10:00", "to" => "10:30"}, "status" => "停用",
         "source_seq" => 3, "revision" => 1},
        {"event_id" => "g2-b", "slot_id" => SLOT_BLANK, "effective_date" => DAY,
         "window" => {"from" => "10:00", "to" => "10:30"}, "status" => nil,
         "source_seq" => 4, "revision" => 1}
      ]
    end

    def late_gen1
      {"event_id" => "g1-late", "slot" => SLOT_BLANK, "day" => DAY,
       "begin" => "09:00", "end" => "11:00", "state" => "",
       "source_seq" => 5, "revision" => 1}
    end

    def report_only
      {"event_id" => "g2-report-only", "slot_id" => SLOT_BLANK, "effective_date" => DAY,
       "origin_report_id" => "gen2-#{DAY}-full-202611052300000800",
       "source_seq" => 6, "revision" => 1}
    end

    def withdrawal_raw
      {"withdrawal_id" => "w-1", "day" => DAY,
       "from" => "10:00", "to" => "10:15",
       "slots" => [SLOT_KEEP, SLOT_BLANK],
       "generations" => [GEN1, GEN2],
       "signed_at" => at(23, 30),
       "reason" => "partial window retraction",
       "source_seq" => 7}
    end

    def build(disk)
      service = Service.new(disk)
      events_gen1.each { |event| service.ingest(GEN1, event) }
      events_gen2.each { |event| service.ingest(GEN2, event) }

      gen1_report = service.issue(
        generation: GEN1, day: DAY, slots: [SLOT_KEEP, SLOT_BLANK],
        issued_at: at(23, 0)
      )
      gen2_report = service.issue(
        generation: GEN2, day: DAY, slots: [SLOT_KEEP, SLOT_BLANK],
        issued_at: at(23, 0)
      )

      service.ingest(GEN1, late_gen1)
      service.ingest_report_only(report_only)
      withdrawal = service.withdraw(withdrawal_raw)
      withdrawal_document = service.write_withdrawal(
        day: DAY,
        issued_at: at(23, 30),
        withdrawal: withdrawal,
        affected: [{"slot" => SLOT_KEEP, "generation" => GEN1, "window" => ["10:00", "10:15"]},
                   {"slot" => SLOT_BLANK, "generation" => GEN2, "window" => ["10:00", "10:15"]}]
      )

      {service: service, gen1_report: gen1_report, gen2_report: gen2_report,
       withdrawal: withdrawal, withdrawal_document: withdrawal_document}
    end
  end
end
