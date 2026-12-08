# frozen_string_literal: true

require "date"

module WarehouseLedger
  # Assigns work performed at a wall-clock time to a business day.
  #
  # A night shift runs past midnight: work done before the warehouse's
  # cutover hour still belongs to the previous calendar day, which is the
  # business day the shift started on.
  module BusinessDay
    module_function

    # @param time [Time] actual processing time
    # @param cutover_hour [Integer] hour (0..23) at which a new business day
    #   starts inside the warehouse
    # @return [Date] business day the time is accounted to
    def call(time, cutover_hour)
      date = time.to_date
      return date - 1 if time.hour < cutover_hour

      date
    end

    # Business day a rostered shift belongs to, derived from its start time.
    #
    # @param start_time [Time] shift start wall-clock time
    # @param cutover_hour [Integer]
    # @return [Date]
    def shift_day(start_time, cutover_hour)
      call(start_time, cutover_hour)
    end
  end
end
