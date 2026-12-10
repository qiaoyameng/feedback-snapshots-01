# frozen_string_literal: true

module Reconciliation
  # An immutable cut of the ledger at one point in time (an evening or
  # morning checkpoint). Sealed results can be reopened any number of times
  # and always show the same entries, even after later receipts arrive.
  class Snapshot
    attr_reader :snapshot_id, :sealed_at, :entries

    def initialize(snapshot_id:, sealed_at:, entries:)
      @snapshot_id = snapshot_id.dup.freeze
      @sealed_at = sealed_at
      @entries = entries.dup.freeze
      freeze
    end

    def reopen
      self
    end

    def find_entry(entry_id)
      @entries.find { |entry| entry.entry_id == entry_id }
    end

    def entries_matching(filters = {})
      @entries.select do |entry|
        filters.all? { |key, value| entry.public_send(key) == value }
      end
    end

    def posted
      @entries.select(&:posted?)
    end

    def pending
      @entries.select(&:pending?)
    end

    # Compare two checkpoints (for example the evening and morning cuts).
    # Late receipts only ever add flows; +affected_periods+ shows which
    # accounting periods those new flows point at.
    def self.diff(older, newer)
      older_ids = older.entries.map(&:entry_id)
      newer_ids = newer.entries.map(&:entry_id)
      added = newer.entries.reject { |entry| older_ids.include?(entry.entry_id) }
      {
        added: added,
        removed: older.entries.reject { |entry| newer_ids.include?(entry.entry_id) },
        affected_periods: added.map(&:period).uniq.compact
      }
    end
  end
end
