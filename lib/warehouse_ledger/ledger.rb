# frozen_string_literal: true

require "set"
require "thread"
require "time"

module WarehouseLedger
  # Entry point: validates inbound events, maintains the wide-table
  # projection and publishes immutable, incrementally written versions.
  class Ledger
    attr_reader :schemas, :reader, :events

    # @param warehouse_ids [Array<String>]
    # @param cutover_hours [Hash{String => Integer}] per-warehouse business
    #   day cutover hour; defaults to 0 (midnight)
    def initialize(warehouse_ids:, cutover_hours: {})
      @warehouse_ids = warehouse_ids.dup
      @cutover_hours = cutover_hours.transform_keys(&:to_s)
      @schemas = Schemas.build(@warehouse_ids)
      @table = WideTable.new
      @writer = Writer.new
      @reader = Reader.new(@writer)
      @events = []
      @versions = []
      @seen_event_ids = Set.new
      @mutex = Mutex.new
    end

    # Registers a roster row (a shift as scheduled by a warehouse).
    #
    # @return [Hash, nil] the stored event, or nil when the row is unchanged
    def register_roster(payload)
      data = @schemas.call_roster(payload)
      @mutex.synchronize do
        ensure_unique_event!(data[:event_id])
        command = data.dup
        command[:shift] = command.delete(:shift_name)
        command[:day] = BusinessDay.shift_day(
          command[:start_time], cutover_for(command[:warehouse])
        )
        outcome = @table.apply_roster(command)
        if outcome == :unchanged
          nil
        else
          mark_event!(data[:event_id])
          record_event(:roster, data)
          last_event
        end
      end
    end

    # Signs an intake (daily report) for one rostered shift.
    #
    # @return [Hash] the stored event
    def record_intake(payload)
      data = @schemas.call_intake(payload)
      @mutex.synchronize do
        ensure_unique_event!(data[:event_id])
        command = data.dup
        command[:shift] = command.delete(:shift_name)
        command[:day] = BusinessDay.call(
          command[:occurred_at], cutover_for(command[:warehouse])
        )
        @table.apply_intake(command)
        mark_event!(data[:event_id])
        record_event(:intake, data)
        last_event
      end
    end

    # Signs a cross-warehouse transfer correction for a single part.
    #
    # @return [Hash] the stored event
    def record_transfer(payload)
      data = @schemas.call_transfer(payload)
      @mutex.synchronize do
        ensure_unique_event!(data[:transfer_id])
        command = data.dup
        command[:day] = resolve_transfer_day(command)
        @table.apply_transfer(command)
        mark_event!(data[:transfer_id])
        record_event(:transfer, data)
        last_event
      end
    end

    # Publishes the current projection as a new signed version.
    #
    # @param reason [String] human label for the receipt/version
    # @param crash_after [Integer, nil] simulate power loss after N writes
    # @return [Receipt]
    # @raise [CrashError] when +crash_after+ triggers; the previous version
    #   stays visible and the publish can be retried
    def publish(reason: "scheduled publish", crash_after: nil)
      @mutex.synchronize do
        grid = @table.materialize
        version = build_version(grid)
        counters = @writer.stage(version, grid, crash_after: crash_after)
        @writer.commit(version)
        @versions << version
        @table.clear_touched!
        Receipt.new(
          version: version,
          cells_written: counters[:cells],
          tombstones_written: counters[:tombstones],
          full_cell_count: @table.total_cell_count,
          reason: reason,
          signed_at: version.published_at
        )
      end
    rescue CrashError
      @writer.abort_staging!
      raise
    end

    # @return [Array<Version>] every signed version, oldest first
    def versions
      @versions.dup
    end

    # @return [Version, nil]
    def version(sequence)
      @versions.find { |signed| signed.sequence == sequence }
    end

    # Full grid as currently projected (not itself a signed version).
    def materialized_grid
      @mutex.synchronize { @table.materialize }
    end

    # Independent recompute: replays the whole event log onto a fresh table.
    #
    # @return [Hash] materialized grid built from scratch
    def independent_recompute
      self.class.replay(
        @events,
        warehouse_ids: @warehouse_ids,
        cutover_hours: @cutover_hours
      )
    end

    # Replays an event log onto an empty ledger and returns its grid.
    def self.replay(events, warehouse_ids:, cutover_hours: {})
      ledger = new(warehouse_ids: warehouse_ids, cutover_hours: cutover_hours)
      events.each do |event|
        payload = event[:payload]
        case event[:type]
        when :roster then ledger.register_roster(payload)
        when :intake then ledger.record_intake(payload)
        when :transfer then ledger.record_transfer(payload)
        else raise Error, "unknown event type #{event[:type].inspect}"
        end
      end
      ledger.materialized_grid
    end

    private

    def cutover_for(warehouse)
      @cutover_hours.fetch(warehouse, 0)
    end

    def resolve_transfer_day(data)
      if data.key?(:business_day) && !data[:business_day].nil?
        data[:business_day]
      else
        BusinessDay.call(
          data[:occurred_at], cutover_for(data[:to_warehouse])
        )
      end
    end

    def build_version(grid)
      sequence = @versions.length + 1
      Version.new(
        sequence: sequence,
        parent_sequence: sequence == 1 ? nil : sequence - 1,
        published_at: Time.now.utc,
        event_count: @events.length,
        cells: grid,
        touched_keys: @table.touched_keys.dup
      )
    end

    def record_event(type, data)
      event = {
        type: type,
        recorded_at: Time.now.utc,
        payload: deep_dup(data)
      }
      @events << event
      event
    end

    def last_event
      @events.last.dup
    end

    def ensure_unique_event!(event_id)
      return if event_id.nil?
      raise DuplicateEventError, "event #{event_id.inspect} already applied" if @seen_event_ids.include?(event_id)
    end

    def mark_event!(event_id)
      @seen_event_ids.add(event_id) unless event_id.nil?
    end

    def deep_dup(value)
      case value
      when Hash then value.transform_values { |item| deep_dup(item) }
      when Array then value.map { |item| deep_dup(item) }
      else value
      end
    end
  end
end
