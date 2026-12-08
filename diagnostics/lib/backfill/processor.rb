# frozen_string_literal: true

require "dry/schema"

module Backfill
  # The real Dry::Schema processor used by the backfill job. Every call is
  # counted so the recovery diagnostic can prove it never re-validates rows
  # that are still effective, confirmed and carrying their original payload.
  class Processor
    SCHEMA = Dry::Schema.Params do
      required(:reg).filled(:string)
      required(:sense).filled(:string)
      required(:vocab).filled(:string)
      required(:retracted).filled(:bool)
      required(:origin).hash do
        required(:doc_id).filled(:string)
        required(:signed_at).filled(:integer)
        required(:signature).filled(:string)
      end
    end

    attr_reader :validation_count

    def initialize
      @validation_count = 0
    end

    def call(item)
      @validation_count += 1
      SCHEMA.call(item)
    end
  end
end
