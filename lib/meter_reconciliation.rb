# frozen_string_literal: true

require_relative "meter_reconciliation/model"
require_relative "meter_reconciliation/csv_io"
require_relative "meter_reconciliation/inbox"
require_relative "meter_reconciliation/engine"
require_relative "meter_reconciliation/batch"
require_relative "meter_reconciliation/ledger"
require_relative "meter_reconciliation/report"
require_relative "meter_reconciliation/demo_fixture"
require_relative "meter_reconciliation/cli"

module MeterReconciliation
  ProductionLedger = Ledger

  module_function

  def new_ledger(**options)
    Ledger.new(**options)
  end
end
