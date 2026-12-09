# frozen_string_literal: true

module WeightLineage
  class Error < StandardError; end

  class ContractError < Error; end

  class UnverifiableConversionError < Error
    attr_reader :unit_from, :unit_to

    def initialize(message, unit_from: nil, unit_to: nil)
      super(message)
      @unit_from = unit_from
      @unit_to = unit_to
    end
  end

  class InvalidWeightError < Error
    attr_reader :role, :business_number

    def initialize(message, role: nil, business_number: nil)
      super(message)
      @role = role
      @business_number = business_number
    end
  end

  class DependencyConflictError < Error
    attr_reader :business_number, :role, :details

    def initialize(message, business_number: nil, role: nil, details: {})
      super(message)
      @business_number = business_number
      @role = role
      @details = details
    end
  end
end
