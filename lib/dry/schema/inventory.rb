# frozen_string_literal: true

require "dry/schema"

module Dry
  module Schema
    # Inventory intake, corrections and audit built on the public Params and
    # JSON schema entry points.
    #
    # @api public
    module Inventory
    end
  end
end

require_relative "inventory/error"
require_relative "inventory/canon"
require_relative "inventory/schemas"
require_relative "inventory/normalizer"
require_relative "inventory/store"
require_relative "inventory/spec_catalog"
require_relative "inventory/projection"
require_relative "inventory/applier"
require_relative "inventory/views"
require_relative "inventory/outcome"
require_relative "inventory/engine"
