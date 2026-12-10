# frozen_string_literal: true

require "date"

require_relative "entry_status"
require_relative "ledger_entry"
require_relative "pending_reason"
require_relative "snapshot"

module Reconciliation
  # The reconciliation ledger. It ingests received source tables and turns
  # every retained cell into one immutable flow, either posted to the
  # official books or held pending with an explicit reason and source.
  class Ledger
    attr_reader :registry, :entries, :snapshots

    def initialize(registry)
      @registry = registry
      @entries = []
      @snapshots = {}
    end

    # Ingst one source table. +received_at+ records when the table arrived,
    # which differs from the issue date for late/make-up receipts. A late
    # receipt never touches existing entries; it only appends flows that
    # point at the period derived from the table's own issue date.
    def ingest(table, received_at: nil)
      received = normalize_time(received_at)
      collisions = table.collision_groups.select { |_, group| group.size > 1 }
      collided_displays = collisions.keys
      approved_by_display =
        collisions.transform_values { |group| group.find(&:approved) }

      new_entries =
        table.each_cell.map do |cell|
          build_entry(table, cell,
                      collided: collided_displays.include?(cell.display_heading),
                      approved_column: approved_by_display[cell.display_heading],
                      received_at: received)
        end

      @entries.concat(new_entries)
      new_entries
    end

    def seal(snapshot_id, sealed_at:)
      snapshot = Snapshot.new(snapshot_id: snapshot_id,
                              sealed_at: normalize_time(sealed_at),
                              entries: @entries.dup)
      @snapshots[snapshot_id] = snapshot
      snapshot
    end

    # Sealed results reopen unchanged, regardless of later receipts.
    def reopen(snapshot_id)
      @snapshots.fetch(snapshot_id).reopen
    end

    def entries_for_period(period)
      @entries.select { |entry| entry.period == period }
    end

    def posted_entries
      @entries.select(&:posted?)
    end

    def pending_entries
      @entries.select(&:pending?)
    end

    # Display heading => every literal raw heading seen on source tables,
    # supporting the "same heading display" view across template editions.
    def heading_display_index
      index = Hash.new { |hash, key| hash[key] = [] }
      @entries.each do |entry|
        pair = { table_id: entry.table_id, raw_heading: entry.raw_heading,
                 header_coordinate: entry.header_coordinate }
        index[entry.display_heading] << pair unless
          index[entry.display_heading].include?(pair)
      end
      index
    end

    private

    def build_entry(table, cell, collided:, approved_column:, received_at:)
      common = {
        entry_id: "#{table.table_id}:#{cell.coordinate}",
        table_id: table.table_id,
        supplier_id: table.supplier_id,
        issue_date: table.issue_date,
        period: table.period,
        raw_heading: cell.raw_heading,
        display_heading: cell.display_heading,
        header_coordinate: cell.column.header_coordinate,
        cell_coordinate: cell.coordinate,
        column_index: cell.column.index,
        row_number: cell.row_number,
        value: cell.value,
        received_at: received_at
      }

      if table.issue_date_missing?
        return pending(common, PendingReason::ISSUE_DATE_MISSING,
                       "source table #{table.table_id} has no issue date")
      end

      if collided && !cell.column.approved?
        detail =
          if approved_column
            "display heading '#{cell.display_heading}' collides at " \
              "#{cell.column.header_coordinate}; approved original column is " \
              "#{approved_column.header_coordinate}"
          else
            "display heading '#{cell.display_heading}' collides at " \
              "#{cell.column.header_coordinate} and no approved original " \
              "column is registered"
          end
        return pending(common, PendingReason::HEADING_COLLISION, detail)
      end

      version = @registry.version_for(table.supplier_id, table.issue_date)
      unless version
        return pending(common, PendingReason::TEMPLATE_REGISTRATION_MISSING,
                       "no registered template edition for supplier " \
                       "#{table.supplier_id} in force on #{table.issue_date}")
      end

      concept = version.concept_for(cell.display_heading)
      unless concept
        return pending(common, PendingReason::HEADING_NOT_INTERPRETED,
                       "template #{version.version_id} does not interpret " \
                       "heading '#{cell.display_heading}'")
      end

      LedgerEntry.new(**common.merge(concept: concept,
                                     version_id: version.version_id,
                                     status: EntryStatus::POSTED))
    end

    def pending(common, reason, detail)
      LedgerEntry.new(**common.merge(concept: nil,
                                     version_id: nil,
                                     status: EntryStatus::PENDING,
                                     pending_reason: reason,
                                     pending_detail: detail))
    end

    def normalize_time(value)
      return value if value.is_a?(Time) || value.nil?

      Time.parse(value.to_s)
    end
  end
end
