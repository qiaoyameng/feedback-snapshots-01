# frozen_string_literal: true

require "set"
require "date"

module WarehouseLedger
  # Mutable in-memory projection of the event log onto wide-table cells.
  #
  # The table only ever changes through validated roster, intake and transfer
  # events. Every apply records the cell coordinates it touched so that a
  # publish can write a delta instead of resending the whole table.
  class WideTable
    # One rostered shift.
    class RosterEntry
      attr_reader :warehouse, :day, :shift, :start_time, :end_time, :status

      def initialize(warehouse:, day:, shift:, start_time:, end_time:, status:)
        @warehouse = warehouse
        @day = day
        @shift = shift
        @start_time = start_time
        @end_time = end_time
        @status = status
        freeze
      end

      def cancelled? = status == "cancelled"
    end

    attr_reader :touched_keys

    def initialize
      @roster = {}
      @shift_parts = {}
      @zero_confirmed = Set.new
      @signed = Set.new
      @ownership = {}
      @touched_keys = []
      @touched_set = Set.new
    end

    # @return [Array<String>]
    def shift_key(warehouse, day, shift)
      [warehouse, day, shift]
    end

    # Applies a validated roster row.
    #
    # @return [Symbol] :created, :updated or :unchanged
    def apply_roster(data)
      key = shift_key(data[:warehouse], data[:day], data[:shift])
      previous = @roster[key]
      entry = RosterEntry.new(
        warehouse: data[:warehouse], day: data[:day], shift: data[:shift],
        start_time: data[:start_time], end_time: data[:end_time],
        status: data[:status]
      )

      if previous.nil?
        @roster[key] = entry
        mark_touched(key)
        :created
      elsif previous.status == entry.status &&
            previous.start_time == entry.start_time && previous.end_time == entry.end_time
        :unchanged
      else
        if entry.cancelled? && @signed.include?(key)
          raise ReferenceError, "cannot cancel signed shift #{key.inspect}"
        end

        old_state = state_of(key, previous)
        @roster[key] = entry
        new_state = state_of(key)
        record_transition(key, old_state, new_state)
        :updated
      end
    end

    # Applies a validated intake (signed daily report for one shift).
    def apply_intake(data)
      key = shift_key(data[:warehouse], data[:day], data[:shift])
      entry = @roster[key] or
        raise ReferenceError, "intake references unknown shift #{key.inspect}"
      raise ReferenceError, "intake references cancelled shift #{key.inspect}" if entry.cancelled?
      raise DuplicateEventError, "shift #{key.inspect} already has a signed intake" if @signed.include?(key)

      if data[:zero_confirmed]
        @zero_confirmed.add(key)
      else
        parts = data[:parts]
        @shift_parts[key] = parts.each_with_object(Set.new) { |part, set| set.add(part) }
        parts.each { |part| claim(part, key) }
      end
      @signed.add(key)
      mark_touched(key)
    end

    # Applies a validated cross-warehouse transfer correction.
    #
    # @return [Hash] :source_key and :destination_key touched
    def apply_transfer(data)
      part_id = data[:part_id]
      source_key = @ownership[part_id] or
        raise ReferenceError, "part #{part_id.inspect} is not owned by any shift"
      unless source_key[0] == data[:from_warehouse]
        raise ReferenceError,
              "part #{part_id.inspect} belongs to #{source_key[0].inspect}, " \
              "not #{data[:from_warehouse].inspect}"
      end

      destination_key = shift_key(
        data[:to_warehouse], data[:day], data[:to_shift]
      )
      destination = @roster[destination_key] or
        raise ReferenceError, "transfer targets unknown shift #{destination_key.inspect}"
      raise ReferenceError, "transfer targets cancelled shift #{destination_key.inspect}" if destination.cancelled?

      # A correction supersedes an earlier signed-empty report at the
      # destination: the original intake stays in the event log, while the
      # current cell becomes counted.
      @zero_confirmed.delete(destination_key)

      @shift_parts.fetch(source_key).delete(part_id)
      @shift_parts[destination_key] ||= Set.new
      @shift_parts.fetch(destination_key).add(part_id)
      claim(part_id, destination_key)

      if @shift_parts.fetch(source_key).empty?
        @shift_parts.delete(source_key)
        @zero_confirmed.add(source_key)
      end
      @signed.add(destination_key)

      # Cell contents change even when the lifecycle state is unchanged
      # (e.g. counted -> counted), so both shifts are always rewritten.
      mark_touched(source_key)
      mark_touched(destination_key)
      {source_key: source_key, destination_key: destination_key}
    end

    # Lifecycle state of a shift without building a Cell.
    def state_of(key, entry = @roster[key])
      return nil if entry.nil?
      return :cancelled if entry.cancelled?
      return :confirmed_zero if @zero_confirmed.include?(key)
      return :counted if @shift_parts.key?(key)

      :unreported
    end

    # Builds the full nested cell grid.
    #
    # @return [Hash] +{warehouse => {day => {shift => {status => Cell}}}}
    def materialize
      @roster.keys.sort.each_with_object({}) do |key, grid|
        warehouse, day, shift = key
        status = state_of(key)
        grid[warehouse] ||= {}
        grid[warehouse][day] ||= {}
        grid[warehouse][day][shift] ||= {}
        grid[warehouse][day][shift][status.to_s] = cell_for(key, status)
      end
    end

    # Number of shift cells a full resend would write.
    def total_cell_count
      @roster.size
    end

    # Resets delta bookkeeping after a successful publish.
    def clear_touched!
      @touched_keys = []
      @touched_set.clear
    end

    # Independent per-part ownership audit for a materialized grid.
    #
    # @return [Hash] part_id => [warehouse, day, shift]
    def self.audit_ownership(cells)
      owners = {}
      cells.each do |warehouse, days|
        days.each do |day, shifts|
          shifts.each do |shift, statuses|
            statuses.each do |status, cell|
              next unless status == "counted"

              cell.parts.each do |part|
                if owners.key?(part)
                  raise Error,
                        "part #{part.inspect} counted in #{owners[part].inspect} " \
                        "and #{[warehouse, day, shift].inspect}"
                end
                owners[part] = [warehouse, day, shift]
              end
            end
          end
        end
      end
      owners
    end
    private

    def cell_for(key, status)
      case status
      when :cancelled then Cell.cancelled
      when :confirmed_zero then Cell.confirmed_zero
      when :unreported then Cell.unreported
      when :counted
        parts = @shift_parts.fetch(key).to_a.sort
        Cell.counted(parts.length, parts)
      end
    end

    def claim(part_id, key)
      @ownership[part_id] = key
    end

    def mark_touched(key)
      return if @touched_set.include?(key)

      @touched_set.add(key)
      @touched_keys << key.dup
    end

    def record_transition(key, old_state, new_state)
      mark_touched(key) unless old_state == new_state
    end
  end
end
