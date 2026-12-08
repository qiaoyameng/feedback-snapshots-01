# frozen_string_literal: true

module WarehouseLedger
  # Write receipt returned when a wide-table version is signed.
  #
  # Receipts make the write amplification observable: +cells_written+ is the
  # delta the writer actually persisted while +full_cell_count+ is what a full
  # resend of the table would have cost.
  class Receipt
    attr_reader :sequence, :parent_sequence, :digest, :reason,
                :cells_written, :tombstones_written, :full_cell_count,
                :event_count, :signed_at

    def initialize(version:, cells_written:, tombstones_written:,
                   full_cell_count:, reason:, signed_at:)
      @sequence = version.sequence
      @parent_sequence = version.parent_sequence
      @digest = version.digest
      @reason = reason
      @cells_written = cells_written
      @tombstones_written = tombstones_written
      @full_cell_count = full_cell_count
      @event_count = version.event_count
      @signed_at = signed_at
      freeze
    end

    # Total persisted writes, tombstones included.
    def total_written
      cells_written + tombstones_written
    end

    # Fraction of a full resend this publish actually wrote.
    def write_ratio
      return 0.0 if full_cell_count.zero?

      total_written.to_f / full_cell_count
    end

    def to_h
      {
        sequence: sequence,
        parent_sequence: parent_sequence,
        digest: digest,
        reason: reason,
        cells_written: cells_written,
        tombstones_written: tombstones_written,
        total_written: total_written,
        full_cell_count: full_cell_count,
        write_ratio: write_ratio.round(6),
        event_count: event_count,
        signed_at: signed_at.iso8601,
        status: "signed"
      }
    end
  end
end
