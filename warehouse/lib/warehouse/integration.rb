# frozen_string_literal: true

module Warehouse
  # The switch for the new-format integration. Core code only asks
  # `gen2?`; nothing in the archival reader depends on the answer.
  module Integration
    @gen2 = false

    module_function

    def gen2?
      @gen2
    end

    def enable_gen2!
      @gen2 = true
    end
  end
end
