# frozen_string_literal: true

require "dry/schema"

require_relative "warehouse_ledger/errors"
require_relative "warehouse_ledger/business_day"
require_relative "warehouse_ledger/cell"
require_relative "warehouse_ledger/schemas"
require_relative "warehouse_ledger/wide_table"
require_relative "warehouse_ledger/version"
require_relative "warehouse_ledger/receipt"
require_relative "warehouse_ledger/reader"
require_relative "warehouse_ledger/ledger"

# Versioned, incrementally maintained warehouse wide tables.
#
# The ledger stores an immutable event log validated through real Dry::Schema
# processors and publishes immutable signed wide-table versions. Cells keep
# confirmed zero, unreported and cancelled shifts apart instead of collapsing
# every empty cell to 0.
module WarehouseLedger
  VERSION = "0.1.0"
end
