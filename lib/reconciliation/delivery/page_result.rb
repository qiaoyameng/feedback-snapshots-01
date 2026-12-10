# frozen_string_literal: true

module Reconciliation
  module Delivery
    # Per-page outcome of checking a shared delivery docket against that
    # page's own actual columns, issue date and quoted raw headings.
    class PageResult
      attr_reader :page_id, :table_id, :issue_date, :allowed_version_ids,
                  :column_checks, :blocking_reason

      def initialize(page_id:, table_id:, issue_date:, allowed_version_ids:,
                     column_checks:, blocking_reason: nil)
        @page_id = page_id.dup.freeze
        @table_id = table_id.dup.freeze
        @issue_date = issue_date
        @allowed_version_ids = allowed_version_ids.dup.freeze
        @column_checks = column_checks.dup.freeze
        @blocking_reason = blocking_reason
        freeze
      end

      def individually_deliverable?
        !@allowed_version_ids.empty?
      end

      def allows?(version_id)
        @allowed_version_ids.include?(version_id)
      end
    end
  end
end
