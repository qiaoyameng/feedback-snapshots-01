# frozen_string_literal: true

module WarehouseLedger
  # Raised to simulate power loss in the middle of a publish.
  class CrashError < Error; end

  # Persistence boundary for published wide-table cells.
  #
  # All writes for a new version land in a private staging area. The running
  # reader only ever sees the last committed view, so a crash after some
  # staging writes can neither expose a half-written table nor duplicate a
  # part's ownership. Recovery discards the stale staging and retries.
  #
  # Visibility changes through a single reference swap of an immutable
  # [version, cells] pair, which makes a reader snapshot atomic even when a
  # publish happens in the middle of the read.
  class Writer
    # Immutable committed read point.
    class Committed
      attr_reader :version, :cells

      def initialize(version, cells)
        @version = version
        @cells = cells
        freeze
      end
    end

    def initialize
      @committed = Committed.new(nil, {})
      @staging = nil
      @staging_version = nil
      @counters = new_counters
    end

    def committed_version
      @committed.version
    end

    # Streams the delta for +version+ into staging.
    #
    # @param version [Version] the version about to be published
    # @param grid [Hash] materialized cell grid of the version
    # @param crash_after [Integer, nil] when set, crash after this many
    #   staging writes to simulate mid-publish power loss
    # @return [Hash] write counters for this attempt
    def stage(version, grid, crash_after: nil)
      @staging_version = version
      staged_cells = @committed.cells.dup
      attempt = new_counters

      version.touched_keys.each do |key|
        warehouse, day, shift = key
        statuses = grid.dig(warehouse, day, shift) || {}
        cell = statuses.values.first
        if cell.nil?
          staged_cells.delete(key)
          attempt[:tombstones] += 1
        else
          staged_cells[key] = cell
          attempt[:cells] += 1
        end
        attempt[:writes] += 1

        if crash_after && attempt[:writes] >= crash_after
          raise CrashError,
                "power lost after #{attempt[:writes]} staged writes " \
                "(version #{version.sequence} uncommitted)"
        end
      end

      @staging = staged_cells
      @counters[:writes] += attempt[:writes]
      @counters[:cells] += attempt[:cells]
      @counters[:tombstones] += attempt[:tombstones]
      attempt
    end

    # Single atomic visibility point: swap the committed pair as one object.
    #
    # @return [Hash] counters that become the publish receipt
    def commit(version)
      raise Error, "nothing staged for commit" unless @staging_version == version

      @committed = Committed.new(version, @staging)
      counters = @counters
      @counters = new_counters
      @staging = nil
      @staging_version = nil
      counters
    end

    # Drops staging after a crash so the retry starts clean.
    def abort_staging!
      @staging = nil
      @staging_version = nil
    end

    # Read path used by running readers; always consistent with its version.
    def committed_snapshot
      @committed
    end

    def read(coordinate)
      @committed.cells[coordinate]
    end

    private

    def new_counters
      {writes: 0, cells: 0, tombstones: 0}
    end
  end
end
