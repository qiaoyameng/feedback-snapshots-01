# frozen_string_literal: true

require "date"

module Reconciliation
  # One formally registered edition of a supplier's CSV template.
  #
  # A version maps the display form of a short heading (see Heading#display)
  # to the accounting concept it represents on that edition, for example
  # +:net_quantity+ on the old template and +:gross_quantity+ on the new one.
  # Editions have an applicability window so an old edition stops being an
  # approved interpretation once the new edition takes over.
  class TemplateVersion
    attr_reader :supplier_id, :version_id, :effective_from, :effective_until,
                :interpretations

    def initialize(supplier_id:, version_id:, effective_from:,
                   interpretations:, effective_until: nil)
      @supplier_id = supplier_id.dup.freeze
      @version_id = version_id.dup.freeze
      @effective_from = parse_date(effective_from)
      @effective_until = parse_date(effective_until)
      @interpretations = interpretations.dup.freeze
      freeze
    end

    def effective_on?(issue_date)
      return false if issue_date.nil?

      date = issue_date.is_a?(Date) ? issue_date : Date.parse(issue_date.to_s)
      return false if date < @effective_from
      return false if @effective_until && date > @effective_until

      true
    end

    def concept_for(display_heading)
      @interpretations[display_heading]
    end

    def interprets?(display_heading)
      @interpretations.key?(display_heading)
    end

    private

    def parse_date(value)
      return nil if value.nil?

      value.is_a?(Date) ? value : Date.parse(value.to_s)
    end
  end
end
