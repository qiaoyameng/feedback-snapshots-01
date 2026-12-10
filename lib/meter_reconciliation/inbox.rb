# frozen_string_literal: true

module MeterReconciliation
  class Receipt
    attr_reader :key, :receipt_id, :received_at, :source_file, :source_row, :delivery_attempts

    def initialize(key:, receipt_id:, received_at:, source_file: nil, source_row: nil)
      @key = key
      @receipt_id = receipt_id
      @received_at = received_at
      @source_file = source_file
      @source_row = source_row
      @delivery_attempts = 1
    end

    def note_delivery!
      @delivery_attempts += 1
    end

    def to_h
      {
        "key" => key, "receipt_id" => receipt_id, "received_at" => received_at,
        "source_file" => source_file, "source_row" => source_row,
        "delivery_attempts" => delivery_attempts
      }
    end

    def self.from_h(hash)
      receipt = new(
        key: hash["key"], receipt_id: hash["receipt_id"], received_at: hash["received_at"],
        source_file: hash["source_file"], source_row: hash["source_row"]
      )
      (hash["delivery_attempts"] || 1).times { receipt.note_delivery! } unless hash["delivery_attempts"].nil?
      receipt
    end
  end

  class Inbox
    attr_reader :events, :receipts, :import_log

    def initialize(clock: -> { Time.now })
      @clock = clock
      @events = {}
      @receipts = {}
      @import_log = []
      @receipt_sequence = 0
    end

    def self.identity_key(event)
      event.identity_key.join("|")
    end

    def receive(event, delivery_attempt: false)
      key = Inbox.identity_key(event)
      if @events.key?(key)
        receipt = @receipts[key]
        receipt&.note_delivery! if delivery_attempt
        return ReceiptResult.new(accepted: false, duplicate: true, event: @events[key], receipt: receipt)
      end

      @events[key] = event
      @receipt_sequence += 1
      receipt = Receipt.new(
        key: key,
        receipt_id: format("RCPT-%06d", @receipt_sequence),
        received_at: @clock.call.iso8601,
        source_file: event.source&.file,
        source_row: event.source&.row
      )
      @receipts[key] = receipt
      ReceiptResult.new(accepted: true, duplicate: false, event: event, receipt: receipt)
    end

    def receive_many(events)
      results = events.map { |event| receive(event) }
      ImportTally.new(
        rows: events.size,
        accepted: results.count { |result| result.accepted? },
        duplicates: results.count { |result| result.duplicate? }
      )
    end

    def register_import(file:, rows:, accepted:, duplicates:)
      entry = {
        "file" => file, "imported_at" => @clock.call.iso8601,
        "rows" => rows, "accepted" => accepted, "duplicates" => duplicates
      }
      @import_log << entry
      entry
    end

    def event_for(key)
      @events[key]
    end

    def receipt_for(device_id, cycle_id, event_no)
      @receipts[[device_id, cycle_id, event_no].join("|")]
    end

    def receipt_count
      @receipts.size
    end

    def unique_event_count
      @events.size
    end

    def events_for_group(group_key)
      @events.values.select { |event| event.group_key == group_key }
    end

    def all_events
      @events.values
    end

    def to_h
      {
        "receipt_sequence" => @receipt_sequence,
        "events" => @events.values.map(&:to_h),
        "receipts" => @receipts.values.map(&:to_h),
        "import_log" => @import_log
      }
    end

    def self.from_h(hash)
      inbox = new
      inbox.instance_variable_set(:@receipt_sequence, hash["receipt_sequence"] || 0)
      (hash["events"] || []).each do |event_h|
        event = Event.from_h(event_h)
        inbox.instance_variable_get(:@events)[Inbox.identity_key(event)] = event
      end
      (hash["receipts"] || []).each do |receipt_h|
        receipt = Receipt.from_h(receipt_h)
        inbox.instance_variable_get(:@receipts)[receipt.key] = receipt
      end
      inbox.instance_variable_set(:@import_log, hash["import_log"] || [])
      inbox
    end
  end

  class ReceiptResult
    attr_reader :event, :receipt

    def initialize(accepted:, duplicate:, event:, receipt:)
      @accepted = accepted
      @duplicate = duplicate
      @event = event
      @receipt = receipt
    end

    def accepted?
      @accepted
    end

    def duplicate?
      @duplicate
    end
  end

  class ImportTally
    attr_reader :rows, :accepted, :duplicates

    def initialize(rows:, accepted:, duplicates:)
      @rows = rows
      @accepted = accepted
      @duplicates = duplicates
    end

    def summary
      { "rows" => rows, "accepted" => accepted, "duplicates" => duplicates }
    end
  end
end
