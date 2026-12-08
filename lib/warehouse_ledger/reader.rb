# frozen_string_literal: true

require "date"

module WarehouseLedger
  # Read model for running report consumers.
  #
  # A snapshot pins the committed version and its cell hash for the whole
  # read. Because the writer never mutates a committed hash in place (it
  # swaps in a fresh one at commit), a snapshot stays stable even while a new
  # publish stages in the background.
  class Reader
    def initialize(writer)
      @writer = writer
    end

    # @return [Version, nil] version currently visible to readers
    def current_version
      @writer.committed_version
    end

    # @return [Cell, nil] the cell when the shift currently reports +status+
    def cell(warehouse, day, shift, status)
      day = day.is_a?(Date) ? day : Date.parse(day.to_s)
      cell = @writer.read([warehouse, day, shift])
      return nil if cell.nil?
      return cell if cell.state.to_s == status.to_s

      nil
    end

    # @return [Snapshot] one consistent read
    def snapshot
      committed = @writer.committed_snapshot
      Snapshot.new(committed.version, committed.cells)
    end

    # Immutable point-in-time read view.
    class Snapshot
      attr_reader :version, :cells

      def initialize(version, cells)
        @version = version
        @cells = cells
        @ownership_index = build_ownership_index
        freeze
      end

      # @return [Array, nil] +[warehouse, day, shift]+ of the owner
      def owner_of(part_id)
        coordinates = @ownership_index.fetch(part_id, [])
        raise Error, "part #{part_id.inspect} has multiple owners: #{coordinates.inspect}" if coordinates.length > 1

        coordinates.first
      end

      # Every part must resolve to exactly one counted cell in a signed read.
      #
      # @return [Boolean]
      def single_ownership?
        @ownership_index.each_value.all? { |coordinates| coordinates.one? }
      end

      attr_reader :ownership_index

      def counted?(part_id)
        @ownership_index.key?(part_id)
      end

      def to_h
        @cells.transform_values(&:to_h)
      end

      private

      def build_ownership_index
        @cells.each_with_object({}) do |(key, cell), index|
          next unless cell.counted?

          cell.parts.each { |part_id| (index[part_id] ||= []) << key }
        end
      end
    end
  end
end
