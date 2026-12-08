# frozen_string_literal: true

require "dry/schema"

module Warehouse
  STATUSES = %w[启用 停用 待核].freeze
  GENERATIONS = %w[gen1 gen2].freeze
  GEN1 = "gen1"
  GEN2 = "gen2"

  DATE_RE = /\A\d{4}-\d{2}-\d{2}\z/
  TIME_RE = /\A([01]\d|2[0-3]):[0-5]\d\z/

  # Every artefact enters and leaves this program through a real Dry::Schema
  # processor. Schemas are defined lazily so that the gen2 integration can be
  # removed entirely while already-issued gen2 reports remain readable.
  module Schemas
    module_function

    def gen1_event
      @gen1_event ||= Dry::Schema.Params do
        required(:event_id).filled(:string)
        required(:slot).filled(:integer)
        required(:day).filled(:string, format?: DATE_RE)
        optional(:begin).filled(:string, format?: TIME_RE)
        optional(:end).filled(:string, format?: TIME_RE)
        optional(:state).maybe(:string, included_in?: Warehouse::STATUSES)
        required(:source_seq).filled(:integer)
        required(:revision).filled(:integer)
        optional(:issued_at).filled(:string)
      end
    end

    def withdrawal
      @withdrawal ||= Dry::Schema.JSON do
        required(:withdrawal_id).filled(:string)
        required(:day).filled(:string, format?: DATE_RE)
        required(:from).filled(:string, format?: TIME_RE)
        required(:to).filled(:string, format?: TIME_RE)
        required(:slots).array(:integer)
        optional(:generations).array(:string, included_in?: Warehouse::GENERATIONS)
        optional(:target_event_ids).array(:string)
        required(:signed_at).filled(:string)
        required(:reason).filled(:string)
        required(:source_seq).filled(:integer)
      end
    end

    def cell
      @cell ||= Dry::Schema.JSON do
        required(:slot).filled(:integer)
        required(:day).filled(:string, format?: DATE_RE)
        optional(:segments).array(:hash)
        optional(:status).maybe(:string, included_in?: Warehouse::STATUSES)
        optional(:minutes_by_status).maybe(:hash)
        optional(:rendered).maybe(:string)
        optional(:trimmed).maybe(:bool)
        optional(:evidence).maybe(:hash)
      end
    end

    def signed_report
      @signed_report ||= Dry::Schema.JSON do
        required(:report_id).filled(:string)
        required(:day).filled(:string, format?: DATE_RE)
        required(:generation).filled(:string, included_in?: Warehouse::GENERATIONS)
        required(:issued_at).filled(:string)
        required(:source_watermark).filled(:integer)
        optional(:kind).maybe(:string, included_in?: %w[full patch trim-wait trim-stop])
        optional(:supersedes).maybe(:string)
        optional(:withdrawal_id).maybe(:string)
        optional(:affected_window).maybe(:array)
        required(:cells).array(:hash)
        required(:summary).hash
        required(:digest).filled(:string)
      end
    end

    def receipt
      @receipt ||= Dry::Schema.JSON do
        required(:report_id).filled(:string)
        required(:generation).filled(:string, included_in?: Warehouse::GENERATIONS)
        required(:day).filled(:string, format?: DATE_RE)
        required(:issued_at).filled(:string)
        required(:report_digest).filled(:string)
        required(:summary).hash
        optional(:note).maybe(:string)
      end
    end

    def withdrawal_receipt
      @withdrawal_receipt ||= Dry::Schema.JSON do
        required(:withdrawal_id).filled(:string)
        required(:issued_at).filled(:string)
        required(:affected).array(:hash)
        required(:summary).hash
        required(:digest).filled(:string)
      end
    end

    def withdrawal_document
      @withdrawal_document ||= Dry::Schema.JSON do
        required(:withdrawal_id).filled(:string)
        required(:day).filled(:string, format?: DATE_RE)
        required(:from).filled(:string, format?: TIME_RE)
        required(:to).filled(:string, format?: TIME_RE)
        required(:slots).array(:integer)
        required(:generations).array(:string, included_in?: Warehouse::GENERATIONS)
        required(:issued_at).filled(:string)
        required(:reason).filled(:string)
        required(:source_seq).filled(:integer)
        required(:affected).array(:hash)
        required(:summary).hash
        required(:digest).filled(:string)
      end
    end

    def day_summary
      @day_summary ||= Dry::Schema.JSON do
        required(:day).filled(:string, format?: DATE_RE)
        required(:generation).filled(:string, included_in?: Warehouse::GENERATIONS)
        required(:issued_at).filled(:string)
        required(:report_ids).array(:string)
        required(:summary).hash
        required(:digest).filled(:string)
      end
    end

    def summary_receipt
      @summary_receipt ||= Dry::Schema.JSON do
        required(:day).filled(:string, format?: DATE_RE)
        required(:issued_at).filled(:string)
        required(:generations).array(:string, included_in?: Warehouse::GENERATIONS)
        required(:summary_digest).filled(:string)
        required(:report_ids).array(:string)
        optional(:note).maybe(:string)
      end
    end

    def history
      @history ||= Dry::Schema.JSON do
        required(:signed_reports).array(:hash)
        required(:receipts).array(:hash)
        optional(:report_only).array(:hash)
        optional(:withdrawals).array(:hash)
        optional(:legacy_reports).array(:hash)
      end
    end

    def read(schema, input, label)
      result = schema.call(input)
      unless result.success?
        raise ArgumentError, "#{label}: #{result.errors.to_h.inspect}"
      end
      stringify(result.to_h)
    end

    def stringify(value)
      case value
      when Hash
        value.to_h { |key, item| [key.to_s, stringify(item)] }
      when Array
        value.map { |item| stringify(item) }
      else
        value
      end
    end
  end
end
