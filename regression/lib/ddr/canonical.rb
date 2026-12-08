# frozen_string_literal: true

require "json"
require "digest"

module DDR
  # Deterministic canonicalization and fingerprints for dictionary rule specs
  # and serialized failure receipts.
  #
  # The data dictionary is plain data (hashes/arrays/symbols/regexps).  Every
  # fragment and every resolved entry plan gets a content fingerprint so that
  # incremental refresh can tell whether a dependency change actually changes
  # the rule an entry compiles to.
  module Canonical
    module_function

    # Convert any spec/receipt value into JSON-safe deterministic data.
    def normalize(value)
      case value
      when Hash
        value.keys.sort_by { |key| key.to_s }.each_with_object({}) do |key, acc|
          acc[key.to_s] = normalize(value[key])
        end
      when Array
        value.map { |item| normalize(item) }
      when Symbol
        { "__symbol__" => value.to_s }
      when Regexp
        { "__regexp__" => value.source, "options" => value.options }
      when Integer, Float, String, TrueClass, FalseClass, NilClass
        value
      else
        value.to_s
      end
    end

    def json(value)
      JSON.generate(normalize(value))
    end

    def fingerprint(value)
      Digest::SHA256.hexdigest(json(value))[0, 16]
    end

    def full_fingerprint(value)
      Digest::SHA256.hexdigest(json(value))
    end

    # Normalize a Dry::Schema result error map into JSON-safe receipt data.
    def receipt_errors(result)
      normalize(result.errors.to_h)
    end

    def receipt_texts(result)
      result.errors.map(&:text)
    end

    def receipt_paths(result)
      result.errors.map { |message| message.path.map { |segment| segment.is_a?(String) ? segment.to_sym : segment } }
    end
  end
end
