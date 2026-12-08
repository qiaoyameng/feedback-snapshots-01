# frozen_string_literal: true

module Warehouse
  module Schemas
    module_function

    def gen2_event
      @gen2_event ||= Dry::Schema.JSON do
        required(:event_id).filled(:string)
        required(:slot_id).filled(:integer)
        required(:effective_date).filled(:string, format?: DATE_RE)
        required(:window).hash do
          optional(:from).filled(:string, format?: TIME_RE)
          optional(:to).filled(:string, format?: TIME_RE)
        end
        optional(:status).maybe(:string, min_size?: 1, included_in?: Warehouse::STATUSES)
        required(:source_seq).filled(:integer)
        required(:revision).filled(:integer)
        optional(:issued_at).filled(:string)
      end
    end

    def report_only_event
      @report_only_event ||= Dry::Schema.JSON do
        required(:event_id).filled(:string)
        required(:slot_id).filled(:integer)
        required(:effective_date).filled(:string, format?: DATE_RE)
        required(:origin_report_id).filled(:string)
        required(:source_seq).filled(:integer)
        required(:revision).filled(:integer)
        optional(:issued_at).filled(:string)
      end
    end
  end
end
