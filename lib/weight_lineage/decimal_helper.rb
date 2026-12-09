# frozen_string_literal: true

require 'bigdecimal'

module WeightLineage
  module DecimalHelper
    module_function

    def parse(value)
      return nil if value.nil?

      text = value.to_s.strip.delete(',')
      return nil if text.empty?

      BigDecimal(text)
    rescue ArgumentError, TypeError
      nil
    end

    def format(value)
      return nil if value.nil?

      decimal = value.is_a?(BigDecimal) ? value : BigDecimal(value.to_s)
      text = decimal.to_s('F')
      text = text.sub(/\A(-?\d+)\.0+\z/, '\1')
      text = text.sub(/(\.\d*?)0+\z/, '\1')
      text = text.sub(/\.\z/, '')
      text
    rescue ArgumentError
      value.to_s
    end

    def canonical_key(value)
      decimal = value.is_a?(BigDecimal) ? value : parse(value)
      decimal.nil? ? nil : format(decimal)
    end
  end
end
