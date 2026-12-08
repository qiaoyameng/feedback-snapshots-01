# frozen_string_literal: true

require "date"
require "json"
require "digest"

module WarehouseLedger
  # An immutable, signed snapshot of the wide table at a point in the log.
  #
  # Versions are append-only: publishing a correction never mutates an
  # already signed version or its digest. Readers resolve a single winner
  # version, so within one read a part can only belong to one published
  # version at a time.
  class Version
    attr_reader :sequence, :parent_sequence, :published_at, :event_count,
                :cells, :touched_keys, :digest

    # @param cells [Hash] nested +{warehouse => {day => {shift => {status => Cell}}}}
    # @param touched_keys [Array<Array>] cell coordinates changed since parent
    def initialize(sequence:, parent_sequence:, published_at:, event_count:,
                   cells:, touched_keys:)
      @sequence = sequence
      @parent_sequence = parent_sequence
      @published_at = published_at
      @event_count = event_count
      @cells = deep_freeze(cells)
      @touched_keys = touched_keys.map(&:freeze).freeze
      @digest = compute_digest
      freeze
    end

    # @return [Cell, Hash, nil] the matching cell, the shift's single cell
    #   when +status+ is omitted, or nil
    def cell(warehouse, day, shift, status = nil)
      day = day.is_a?(Date) ? day : Date.parse(day.to_s)
      statuses = @cells.dig(warehouse, day, shift)
      return nil if statuses.nil?
      return statuses.values.first if status.nil?

      statuses[status.to_s]
    end

    # Grid of every rostered shift across all known warehouses and days.
    #
    # @return [Array<Hash>] one row per (warehouse, day, shift)
    def rows
      @cells.flat_map do |warehouse, days|
        days.flat_map do |day, shifts|
          shifts.map do |shift, statuses|
            {warehouse: warehouse, day: day, shift: shift, cells: statuses}
          end
        end
      end
    end

    # Plain, JSON-safe rendering suitable for reports and assertions.
    def to_h
      rendered = @cells.transform_values do |days|
        days.transform_values do |shifts|
          shifts.transform_values do |statuses|
            statuses.transform_values(&:to_h)
          end
        end
      end
      {
        sequence: sequence,
        parent_sequence: parent_sequence,
        published_at: published_at.iso8601,
        event_count: event_count,
        digest: digest,
        touched_keys: touched_keys.map { |key| key.map { |v| v.is_a?(Date) ? v.iso8601 : v } },
        cells: rendered
      }
    end

    private

    def deep_freeze(cells)
      cells.each_value do |days|
        days.each_value do |shifts|
          shifts.each_value do |statuses|
            statuses.each_value(&:freeze)
            statuses.freeze
          end
          shifts.freeze
        end
        days.freeze
      end
      cells.freeze
    end

    def compute_digest
      canonical = @cells.keys.sort.map do |warehouse|
        [warehouse, digest_warehouse(warehouse)].join("|")
      end
      Digest::SHA256.hexdigest(canonical.join("\n"))
    end

    def digest_warehouse(warehouse)
      @cells.fetch(warehouse).keys.sort.map do |day|
        statuses = @cells.fetch(warehouse).fetch(day)
        rendered = statuses.keys.sort.map do |shift|
          cells = statuses.fetch(shift)
          "#{shift}:#{cells.keys.sort.map { |status| "#{status}=#{render_cell(cells[status])}" }.join(",")}"
        end
        "#{day.iso8601}:#{rendered.join(";")}"
      end.join("\n")
    end

    def render_cell(cell)
      JSON.generate(cell.to_h)
    end
  end
end
