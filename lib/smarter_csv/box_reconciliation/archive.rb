# frozen_string_literal: true

module SmarterCSV
  module BoxReconciliation
    # A simple in-memory archive for a large box store, organized by station.
    #
    # Whole-store re-verification would be wasteful because a permit correction is
    # station-local: batches and boxes belong to one station and cannot cross into
    # another station's reconciliation. This archive therefore caches the normalized
    # inputs per station and only rebuilds the stations that were actually changed.
    #
    # +reverify+ returns a Problem whose inputs are limited to the affected stations.
    # Every other station's cached Problem remains valid and is returned as-is.
    class Archive
      Entry = Struct.new(:boxes, :batches, :permits, :open_permits)

      attr_reader :reverified_stations

      def initialize
        @entries = {}
        @problems = {}
        @dirty = {}
        @reverified_stations = []
      end

      def put_boxes(station, boxes)
        station = station.to_s
        entry_for(station).boxes = boxes || []
        invalidate(station)
      end

      def put_batches(station, batches)
        station = station.to_s
        entry_for(station).batches = batches || []
        invalidate(station)
      end

      def put_permits(station, permits, open_permits: false)
        station = station.to_s
        entry = entry_for(station)
        entry.permits = permits || []
        entry.open_permits = open_permits
        invalidate(station)
      end

      def stations
        (@entries.keys + @problems.keys).uniq.sort
      end

      def problem_for(station)
        station = station.to_s
        @problems[station] ||= build_problem(station)
      end

      # Run reconciliation. +all: true+ re-verifies every station's inputs; without
      # it only stations whose inputs changed are rebuilt. Either way, every station's
      # cached Problem remains available afterwards.
      def reverify(stations: nil, all: false)
        wanted = (stations || self.stations).map(&:to_s)
        rebuilt = []
        wanted.sort.each do |station|
          next if !all && @problems.key?(station) && !dirty?(station)

          @problems[station] = build_problem(station)
          @dirty.delete(station)
          rebuilt << station
        end

        @reverified_stations = rebuilt
        combined = wanted.sort.map do |station|
          [station, problem_for(station)]
        end
        CombinedResult.new(by_station: combined.to_h, touched: rebuilt)
      end

      def touched_inputs(stations)
        stations.map(&:to_s).sort.flat_map do |station|
          problem = problem_for(station)
          problem.boxes.map { |box| [:box, box.box_no, station] } +
            problem.batches.map { |batch| [:batch, batch.batch_id, station] }
        end
      end

      private

      def entry_for(station)
        @entries[station] ||= Entry.new([], [], [], false)
      end

      def dirty?(station)
        @dirty.key?(station)
      end

      def invalidate(station)
        @dirty[station] = true
        @problems.delete(station)
      end

      def build_problem(station)
        entry = @entries[station] || Entry.new([], [], [], false)
        Problem.new(
          boxes: entry.boxes,
          batches: entry.batches,
          permits: entry.permits,
          open_permits: entry.open_permits
        )
      end
    end

    # The result of +Archive#reverify+.
    class CombinedResult
      attr_reader :by_station, :touched

      def initialize(by_station:, touched:)
        @by_station = by_station
        @touched = touched
        freeze
      end

      def [](station)
        @by_station[station.to_s]
      end

      def stations
        @by_station.keys
      end

      def touched?(station)
        @touched.include?(station.to_s)
      end

      def to_h
        { touched: @touched, stations: @by_station.transform_values(&:to_h) }
      end
    end
  end
end
