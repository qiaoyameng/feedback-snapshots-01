# frozen_string_literal: true

module WarehouseLedger
  # A single (warehouse, business day, shift, status) wide-table cell.
  #
  # The state is never collapsed to a bare integer so that an empty shift can
  # still explain itself:
  #
  # * +:unreported+ - no roster row / intake ever arrived for the shift
  # * +:confirmed_zero+ - the shift ran and an empty intake was signed
  # * +:cancelled+ - the shift was cancelled on the roster
  # * +:counted+ - parts were signed into the shift; +count+ is authoritative
  #
  # Only counted cells carry a numeric count. Rendering an unreported cell as
  # 0 is exactly the inventory mistake this type prevents.
  class Cell
    STATES = %i[unreported confirmed_zero cancelled counted].freeze

    attr_reader :state, :count, :parts

    def self.unreported = new(:unreported)

    def self.confirmed_zero = new(:confirmed_zero)

    def self.cancelled = new(:cancelled)

    def self.counted(count, parts)
      new(:counted, count, parts.dup)
    end

    def initialize(state, count = nil, parts = nil)
      raise ArgumentError, "unknown cell state #{state.inspect}" unless STATES.include?(state)

      @state = state
      @count = state == :counted ? count : nil
      @parts = state == :counted ? parts : nil
      freeze
    end

    def unreported? = state == :unreported

    def confirmed_zero? = state == :confirmed_zero

    def cancelled? = state == :cancelled

    def counted? = state == :counted

    # Numeric view of the cell. Unreported returns nil on purpose: callers
    # must distinguish "nothing was reported" from a signed zero.
    def value
      case state
      when :counted then count
      when :confirmed_zero then 0
      end
    end

    def ==(other)
      other.is_a?(Cell) && state == other.state &&
        count == other.count && parts == other.parts
    end
    alias_method :eql?, :==

    def hash
      [state, count, parts].hash
    end

    def to_h
      base = {state: state}
      base[:count] = count if counted?
      base[:parts] = parts.dup if counted?
      base
    end

    def inspect
      "#<WarehouseLedger::Cell #{to_h.inspect}>"
    end
  end
end
