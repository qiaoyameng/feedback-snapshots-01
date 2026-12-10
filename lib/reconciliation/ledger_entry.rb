# frozen_string_literal: true

require "date"

require_relative "entry_status"

module Reconciliation
  # One accounting flow (流水) produced from a single source cell.
  # Entries are value objects: sealing freezes them and late receipts never
  # mutate an existing entry, they only add new flows pointing at a period.
  class LedgerEntry
    attr_reader :entry_id, :table_id, :batch_id, :supplier_id, :issue_date,
                :period, :raw_heading, :display_heading, :header_coordinate,
                :cell_coordinate, :column_index, :row_number, :value, :concept,
                :version_id, :status, :pending_reason, :pending_detail,
                :received_at, :superseded_by

    def initialize(**attributes)
      attributes.each do |name, value|
        raise ArgumentError, "unknown attribute #{name}" unless
          %i[entry_id table_id batch_id supplier_id issue_date period
             raw_heading display_heading header_coordinate cell_coordinate
             column_index row_number value concept version_id status
             pending_reason pending_detail received_at superseded_by]
            .include?(name)

        instance_variable_set("@#{name}", freeze_value(value))
      end
      @pending_reason ||= nil
      @pending_detail ||= nil
      @batch_id ||= nil
      @superseded_by ||= nil
      freeze
    end

    def posted?
      @status == EntryStatus::POSTED
    end

    def pending?
      @status == EntryStatus::PENDING
    end

    def to_attributes
      {
        entry_id: @entry_id, table_id: @table_id, batch_id: @batch_id,
        supplier_id: @supplier_id, issue_date: @issue_date, period: @period,
        raw_heading: @raw_heading, display_heading: @display_heading,
        header_coordinate: @header_coordinate, cell_coordinate: @cell_coordinate,
        column_index: @column_index, row_number: @row_number, value: @value,
        concept: @concept, version_id: @version_id, status: @status,
        pending_reason: @pending_reason, pending_detail: @pending_detail,
        received_at: @received_at, superseded_by: @superseded_by
      }
    end

    private

    def freeze_value(value)
      case value
      when Numeric, Symbol, nil, true, false, Date, Time
        value
      else
        value.dup.freeze
      end
    end
  end
end
