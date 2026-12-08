# frozen_string_literal: true

module DDR
  # Dictionary filter strategies compiled into real Dry::Schema
  # `before(:value_coercer)` steps.  These prune array members from the raw
  # input before coercion/validation, which is exactly the "returns fewer
  # items from the original array" branch behavior under regression.
  module Filters
    STRATEGIES = {
      # Keep elements that are integers or numeric strings (optionally signed).
      prune_numeric: lambda do |result, key_name|
        raw = result[key_name]
        return unless raw.is_a?(Array)

        kept = raw.select do |item|
          item.is_a?(Numeric) || item.to_s.match?(/\A-?\d+\z/)
        end

        result.update(key_name => kept)
      end,

      # Drop nil / empty-string / empty-array members.
      compact_blank: lambda do |result, key_name|
        raw = result[key_name]
        return unless raw.is_a?(Array)

        kept = raw.reject do |item|
          item.nil? || item == "" || (item.respond_to?(:empty?) && item.empty?)
        end

        result.update(key_name => kept)
      end
    }.freeze

    def self.apply(strategy_name, result, key_name)
      strategy = STRATEGIES[strategy_name]
      raise ArgumentError, "unknown dictionary filter strategy: #{strategy_name.inspect}" unless strategy

      strategy.call(result, key_name)
    end

    # Map a pruned-array index back to the original array index using the
    # keep map produced by a filter.  Used by the receipt alignment audit.
    def self.original_index(keep_map, pruned_index)
      keep_map[pruned_index]
    end
  end
end
