# frozen_string_literal: true

require "dry/schema"

module Dry
  module Schema
    module Inventory
      # Input schemas built through the public Dry::Schema entry points.
      #
      # Each logical input has a Params variant and a JSON variant. The engine
      # selects one by the `via:` argument, and both must produce the same
      # canonical payload.
      #
      # @api private
      module Schemas
        QUANTITY_CORRECTION = "quantity_correction"
        CARTON_SPEC_ERRATUM = "carton_spec_erratum"
        CARTON_SPEC_BASELINE = "carton_spec_baseline"

        DOCUMENT_IDS = %w[document_id form business_date items].freeze

        module_function

        def document_params
          @document_params ||= Dry::Schema.Params do
            required(:document_id).filled(:string)
            required(:form).filled(:string, included_in: Canon::FORMS)
            required(:business_date).value(:date)
            required(:items).array(:hash) do
              required(:item_id).filled(:string)
              required(:sku).filled(:string)
              required(:qty).value(:decimal, gt: 0)
              optional(:unit).maybe(:string)
            end
          end
        end

        def document_json
          @document_json ||= Dry::Schema.JSON do
            required(:document_id).filled(:string)
            required(:form).filled(:string, included_in: Canon::FORMS)
            required(:business_date).value(:date)
            required(:items).array(:hash) do
              required(:item_id).filled(:string)
              required(:sku).filled(:string)
              required(:qty).value(:decimal, gt: 0)
              optional(:unit).maybe(:string)
            end
          end
        end

        def baseline_params
          @baseline_params ||= Dry::Schema.Params do
            required(:spec_id).filled(:string)
            required(:reviewed_at).value(:date)
            required(:entries).array(:hash) do
              required(:sku).filled(:string)
              required(:kg_per_carton).value(:decimal, gt: 0)
            end
          end
        end

        def baseline_json
          @baseline_json ||= Dry::Schema.JSON do
            required(:spec_id).filled(:string)
            required(:reviewed_at).value(:date)
            required(:entries).array(:hash) do
              required(:sku).filled(:string)
              required(:kg_per_carton).value(:decimal, gt: 0)
            end
          end
        end

        def quantity_correction_params
          @quantity_correction_params ||= Dry::Schema.Params do
            required(:revision_id).filled(:string)
            required(:type).filled(:string, eql?: QUANTITY_CORRECTION)
            required(:issued_at).value(:date)
            required(:targets).array(:hash) do
              required(:item_id).filled(:string)
              required(:corrected_qty).value(:decimal, gt: 0)
              optional(:unit).maybe(:string)
              optional(:direct).maybe(:bool)
            end
          end
        end

        def quantity_correction_json
          @quantity_correction_json ||= Dry::Schema.JSON do
            required(:revision_id).filled(:string)
            required(:type).filled(:string, eql?: QUANTITY_CORRECTION)
            required(:issued_at).value(:date)
            required(:targets).array(:hash) do
              required(:item_id).filled(:string)
              required(:corrected_qty).value(:decimal, gt: 0)
              optional(:unit).maybe(:string)
              optional(:direct).maybe(:bool)
            end
          end
        end

        def carton_spec_erratum_params
          @carton_spec_erratum_params ||= Dry::Schema.Params do
            required(:revision_id).filled(:string)
            required(:type).filled(:string, eql?: CARTON_SPEC_ERRATUM)
            required(:issued_at).value(:date)
            required(:spec_id).filled(:string)
            required(:effective_dates).array(:string)
            required(:entries).array(:hash) do
              required(:sku).filled(:string)
              required(:kg_per_carton).value(:decimal, gt: 0)
            end
          end
        end

        def carton_spec_erratum_json
          @carton_spec_erratum_json ||= Dry::Schema.JSON do
            required(:revision_id).filled(:string)
            required(:type).filled(:string, eql?: CARTON_SPEC_ERRATUM)
            required(:issued_at).value(:date)
            required(:spec_id).filled(:string)
            required(:effective_dates).array(:string)
            required(:entries).array(:hash) do
              required(:sku).filled(:string)
              required(:kg_per_carton).value(:decimal, gt: 0)
            end
          end
        end

        def document(via)
          entry(via, :document)
        end

        def revision(raw, via)
          type = Canon.string(raw[:type] || raw["type"]).to_s.strip
          case type
          when QUANTITY_CORRECTION then entry(via, :quantity_correction)
          when CARTON_SPEC_ERRATUM then entry(via, :carton_spec_erratum)
          else
            raise UnknownRevisionType.new(raw[:revision_id] || raw["revision_id"], type)
          end
        end

        def baseline(via)
          entry(via, :baseline)
        end

        def entry(via, name)
          unless %i[params json].include?(via)
            raise ArgumentError, "unknown schema entry point #{via.inspect}, expected :params or :json"
          end

          public_send("#{name}_#{via}")
        end
      end
    end
  end
end
