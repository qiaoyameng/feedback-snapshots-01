# frozen_string_literal: true

require "json"
require "fileutils"

module MeterReconciliation
  class Ledger
    attr_reader :inbox, :devices, :work_orders, :restarts, :corrections, :cycles,
                :store, :acks, :clock

    def initialize(clock: -> { Time.now })
      @clock = clock
      @inbox = Inbox.new(clock: clock)
      @devices = {}
      @work_orders = []
      @restarts = []
      @corrections = []
      @cycles = {}
      @store = VersionStore.new
      @acks = {}
    end

    def now_iso
      @clock.call.iso8601
    end

    def device(device_id)
      @devices[device_id.to_s]
    end

    def devices_registry_present?
      !@devices.empty?
    end

    def register_device(device)
      @devices[device.device_id] = device
      device
    end

    def register_work_order(work_order)
      @work_orders.delete_if { |existing| existing.group_key == work_order.group_key &&
                                          existing.work_order_id == work_order.work_order_id }
      @work_orders << work_order
      work_order
    end

    def register_restart(restart)
      @restarts.delete_if { |existing| existing.restart_id == restart.restart_id }
      @restarts << restart
      restart
    end

    def confirm_restart(restart_id)
      record = @restarts.find { |restart| restart.restart_id == restart_id }
      raise Error, "unknown restart record: #{restart_id}" unless record

      confirmed = RestartRecord.new(
        restart_id: record.restart_id, device_id: record.device_id, cycle_id: record.cycle_id,
        baseline_reading: record.baseline_reading, occurred_at: record.occurred_at_text,
        shift: record.shift, confirmed: true, result_ref: record.result_ref, source: record.source
      )
      register_restart(confirmed)
      confirmed
    end

    def register_correction(correction)
      @corrections.delete_if { |existing| existing.correction_id == correction.correction_id }
      @corrections << correction
      correction
    end

    def register_cycle_signature(device_id, cycle_id, signature:, signed: true)
      @cycles["#{device_id}|#{cycle_id}"] = { "signature" => signature, "signed" => signed }
    end

    def cycle_signed?(device_id, cycle_id)
      entry = @cycles["#{device_id}|#{cycle_id}"]
      entry.nil? ? false : entry["signed"] != false
    end

    def work_order_for(group_key)
      @work_orders.find { |work_order| work_order.group_key == group_key }
    end

    def restarts_for(group_key)
      device_id, cycle_id = group_key.split("|", 2)
      @restarts.select do |restart|
        restart.device_id == device_id && (restart.cycle_id.nil? || restart.cycle_id == cycle_id)
      end
    end

    def corrections_for(group_key)
      @corrections.select { |correction| correction.group_key == group_key }
    end

    def group_keys
      @inbox.all_events.map(&:group_key).uniq
    end

    def receive_event(event)
      @inbox.receive(event)
    end

    def receive_events(events)
      @inbox.receive_many(events)
    end

    def load_devices_csv(path)
      count = 0
      CsvIo.each_record(path) do |record, row_number|
        register_device(Device.new(
          device_id: record["device_id"],
          name: record["device_name"],
          confirmed: CsvIo.boolean_value(record["confirmed"], default: true)
        ))
        count += 1
      end
      count
    end

    def load_work_orders_csv(path)
      count = 0
      CsvIo.each_record(path) do |record, row_number|
        register_work_order(WorkOrder.new(
          work_order_id: record["work_order_id"],
          device_id: record["device_id"],
          cycle_id: record["cycle_id"],
          opening_total: record["opening_total"],
          issued_at: record["issued_at"],
          confirmed: CsvIo.boolean_value(record["confirmed"], default: true),
          cycle_signature: record["cycle_signature"],
          source: SourceRef.new(file: path, row: row_number)
        ))
        count += 1
      end
      count
    end

    def load_restarts_csv(path)
      count = 0
      CsvIo.each_record(path) do |record, row_number|
        register_restart(RestartRecord.new(
          restart_id: record["restart_id"],
          device_id: record["device_id"],
          cycle_id: record["cycle_id"],
          baseline_reading: record["baseline_reading"] || 0,
          occurred_at: record["restarted_at"] || record["occurred_at"],
          shift: record["shift"],
          confirmed: CsvIo.boolean_value(record["confirmed"], default: true),
          result_ref: record["result_ref"],
          source: SourceRef.new(file: path, row: row_number)
        ))
        count += 1
      end
      count
    end

    def load_corrections_csv(path)
      count = 0
      CsvIo.each_record(path) do |record, row_number|
        register_correction(Correction.new(
          correction_id: record["correction_id"],
          device_id: record["device_id"],
          cycle_id: record["cycle_id"],
          target_event_no: record["target_event_no"],
          old_reading: record["old_reading"],
          corrected_reading: record["corrected_reading"],
          approved: CsvIo.boolean_value(record["approved"], default: true),
          approved_at: record["approved_at"],
          reason: record["reason"],
          source: SourceRef.new(file: path, row: row_number)
        ))
        count += 1
      end
      count
    end

    def load_events_csv(path)
      events = []
      CsvIo.each_record(path) do |record, row_number|
        events << event_from_record(record, path, row_number)
      end
      tally = receive_events(events)
      @inbox.register_import(
        file: path, rows: tally.rows, accepted: tally.accepted, duplicates: tally.duplicates
      )
      { file: path, rows: tally.rows, accepted: tally.accepted,
        duplicates: tally.duplicates, events: events }
    end

    def event_from_record(record, path, row_number)
      Event.new(
        event_no: record["event_no"],
        device_id: record["device_id"],
        cycle_id: record["cycle_id"],
        shift: record["shift"],
        shift_date: record["shift_date"],
        occurred_at: record["occurred_at"],
        reading: record["reading"],
        sequence: record["sequence"],
        source: SourceRef.new(file: path, row: row_number)
      )
    end

    def affected_groups_for(corrections = @corrections.select(&:approved?))
      corrections.map(&:group_key).uniq
    end

    def build_batch(kind: "daily_report", trigger: "reconciliation", recompute: :all,
                    input_summary: nil)
      parent = @store.current
      sequence = @store.sequence + 1
      version_id = @store.next_id
      scope = recompute == :all ? nil : Array(recompute)

      candidate = BatchBuilder.new(self).build(
        version_id, sequence, kind: kind, trigger: trigger, parent: parent,
        recompute_scope: scope, input_summary: input_summary
      )
      candidate.freeze_snapshot!
      @store.publish(candidate)
      candidate
    end

    def acknowledge(version_id, party: "总账")
      version = @store.get(version_id)
      @acks[version_id] ||= []
      @acks[version_id] << { "party" => party, "at" => now_iso, "version_id" => version_id }
      version
    end

    def acknowledgements(version_id)
      @acks[version_id] || []
    end

    def current_version
      @store.current
    end

    def version(version_id)
      @store.get(version_id)
    end

    def diff(from_id, to_id)
      @store.diff(from_id, to_id)
    end

    def archive_lines(version_id = nil)
      version = version_id ? @store.get(version_id) : @store.current
      version.lines
    end

    def pending_lines(version_id = nil)
      archive_lines(version_id).select { |line| line.status == "pending" }
    end

    def save_json(path)
      FileUtils.mkdir_p(File.dirname(path))
      File.write(path, JSON.pretty_generate(to_h), encoding: "utf-8")
      path
    end

    def to_h
      {
        "format" => "meter-reconciliation-ledger", "version" => VERSION,
        "inbox" => @inbox.to_h,
        "devices" => @devices.values.map(&:to_h),
        "work_orders" => @work_orders.map(&:to_h),
        "restarts" => @restarts.map(&:to_h),
        "corrections" => @corrections.map(&:to_h),
        "cycles" => @cycles,
        "acks" => @acks,
        "store" => @store.to_h
      }
    end

    def self.load_json(path)
      data = JSON.parse(File.read(path, encoding: "utf-8"))
      from_h(data)
    end

    def self.from_h(data)
      ledger = new
      (data["devices"] || []).each { |hash| ledger.register_device(Device.from_h(hash)) }
      (data["work_orders"] || []).each { |hash| ledger.register_work_order(WorkOrder.from_h(hash)) }
      (data["restarts"] || []).each { |hash| ledger.register_restart(RestartRecord.from_h(hash)) }
      (data["corrections"] || []).each { |hash| ledger.register_correction(Correction.from_h(hash)) }
      (data["cycles"] || {}).each do |key, entry|
        device_id, cycle_id = key.split("|", 2)
        ledger.register_cycle_signature(device_id, cycle_id,
                                        signature: entry["signature"], signed: entry["signed"] != false)
      end
      ledger.instance_variable_set(:@inbox, Inbox.from_h(data["inbox"] || {}))
      ledger.instance_variable_set(:@store, VersionStore.from_h(data["store"] || {}))
      ledger.instance_variable_set(:@acks, data["acks"] || {})
      ledger
    end
  end
end
