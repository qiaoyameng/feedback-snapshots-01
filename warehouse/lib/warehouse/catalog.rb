# frozen_string_literal: true

require "json"
require "fileutils"

require_relative "partitions"
require_relative "projection"
require_relative "schemas"

module Warehouse
  # Deterministic catalogue of 60,000 slots over one month. Each day's event
  # shard holds one record per slot (the baseline "启用" change); one extra
  # record per day perturbs a small window of one slot so that a cell has a
  # non-default segment to render.
  module Catalog
    SLOTS = 60_000
    DAYS = (1..30).map { |index| format("2026-11-%02d", index) }.freeze

    module_function

    def build(root, slots: SLOTS, days: DAYS, base_day: "2026-11-05", base_status: "启用")
      FileUtils.mkdir_p(File.join(root, "shards"))
      days.each do |day|
        write_day(root, day, slots: slots, base_day: base_day, base_status: base_status)
      end
      {
        "root" => root,
        "slots" => slots,
        "days" => days,
        "base_day" => base_day,
        "base_status" => base_status
      }
    end

    def write_day(root, day, slots:, base_day:, base_status:)
      path = File.join(root, Partitions.shard_name("events", day, GEN1))
      FileUtils.mkdir_p(File.dirname(path))
      File.open("#{path}.tmp", "w") do |file|
        slots.times do |slot|
          file.write(JSON.generate(base_record(slot, day, base_status)))
          file.write("\n")
        end
        file.write(JSON.generate(perturb_record(day == base_day ? slots - 1 : slots - 2, day)))
        file.write("\n")
      end
      File.rename("#{path}.tmp", path)
    end

    def base_record(slot, day, base_status)
      {
        "event_id" => "base-#{day}-#{slot}",
        "generation" => GEN1,
        "kind" => "change",
        "slot" => slot,
        "day" => day,
        "window" => [0, 1440],
        "status_intent" => base_status,
        "source_seq" => slot,
        "revision" => 1,
        "received_seq" => slot,
        "evidence" => {"schema" => "Dry::Schema.Params", "status_key_present" => true}
      }
    end

    # A 30-minute perturbation at 10:00-10:30, which a same-day change would
    # have to re-render.
    def perturb_record(slot, day)
      {
        "event_id" => "perturb-#{day}-#{slot}",
        "generation" => GEN1,
        "kind" => "change",
        "slot" => slot,
        "day" => day,
        "window" => [600, 630],
        "status_intent" => "停用",
        "source_seq" => slots_plus(slot),
        "revision" => 2,
        "received_seq" => slots_plus(slot),
        "evidence" => {"schema" => "Dry::Schema.Params", "status_key_present" => true}
      }
    end

    def slots_plus(slot)
      10_000_000 + slot
    end

    # Reads only the shard for `day`, then filters to the affected slot. This
    # is the "incremental" path.
    def incremental_read(root, day:, slot:, generation: GEN1)
      records, bytes = Partitions.read_shard(root, kind: "events", day: day, generation: generation)
      events = records.select { |record| record["slot"] == slot }
      {events: events, bytes: bytes, records: records.length, kept: events.length}
    end

    # Reads all 30 day shards. This is the "month replay" baseline.
    def month_read(root, days: DAYS, generation: GEN1)
      bytes = 0
      records = 0
      days.each do |day|
        list, size = Partitions.read_shard(root, kind: "events", day: day, generation: generation)
        bytes += size
        records += list.length
      end
      {bytes: bytes, records: records, days: days.length, files: days.length}
    end

    def shard_files(root)
      Dir[File.join(root, "shards", "*.jsonl")].sort
    end

    # Append one small-window change to a day shard. One file is rewritten;
    # the slot's other records (if any) stay in the shard.
    def append_day(root, day, slot:, window:, status:, generation: GEN1)
      records, = Partitions.read_shard(root, kind: "events", day: day, generation: generation)
      event = {
        "event_id" => "change-#{day}-#{slot}-#{window[0]}",
        "generation" => generation,
        "kind" => "change",
        "slot" => slot,
        "day" => day,
        "window" => window,
        "status_intent" => status,
        "source_seq" => 20_000_000 + slot,
        "revision" => 3,
        "received_seq" => 20_000_000 + slot,
        "evidence" => {"schema" => "Dry::Schema.Params", "status_key_present" => true}
      }
      Partitions.write_shard(root, kind: "events", day: day, generation: generation,
        records: records + [event])
      event
    end

    # Reproject one slot/day after the append. Only the events of that slot
    # are fed to the projector.
    def project_day(root, day, slot, generation: GEN1)
      events, = Partitions.read_shard(root, kind: "events", day: day, generation: generation)
      slot_events = events.select { |record| record["slot"] == slot }
      Projection.project(slot_events)["segments"].map do |segment|
        [segment["from_label"], segment["to_label"], segment["status"]]
      end
    end

    def snapshot_cells(root, day, generation: GEN1)
      events, = Partitions.read_shard(root, kind: "events", day: day, generation: generation)
      events.group_by { |record| record["slot"] }.sort_by { |slot, _| slot }.map do |slot, slot_events|
        Projection.project(slot_events)["segments"].map do |segment|
          [segment["from_label"], segment["to_label"], segment["status"]]
        end
      end
    end

    # Snapshot the day, append a small-window change to one slot, snapshot
    # again, and report how many *other* slots changed. The correct answer is
    # zero: only the changed slot's own grid may move.
    def rerendered_incorrectly?(root, day, changed_slot:, window:, generation: GEN1)
      before = snapshot_cells(root, day, generation: generation)
      append_day(root, day, slot: changed_slot, window: window, status: "待核", generation: generation)
      after = snapshot_cells(root, day, generation: generation)
      changed = before.each_index.count do |index|
        index != changed_slot && before[index] != after[index]
      end
      {"changed_other_slots" => changed, "total_slots" => before.length}
    end
  end
end
