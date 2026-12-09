# frozen_string_literal: true

require "smarter_csv/box_reconciliation/model"
require "smarter_csv/box_reconciliation/input"
require "smarter_csv/box_reconciliation/outcome"
require "smarter_csv/box_reconciliation/problem"
require "smarter_csv/box_reconciliation/archive"

module SmarterCSV
  # Reconciling fixed-width scanner box manifests against supplier CSV loose-piece
  # batches.
  #
  #   problem = SmarterCSV::BoxReconciliation.problem(
  #     boxes: boxes, batches: batches, permits: permits
  #   )
  #   problem.result.status        # => :unique, :ambiguous, or :unreconcilable
  #   problem.result.allocation    # => the unique hand-off allocation
  #   problem.result.witnesses     # => two genuinely balanced allocations
  #   problem.result.diagnosis     # => boxes / batches that cannot be honoured
  module BoxReconciliation
    def self.problem(boxes:, batches:, permits: nil, open_permits: false)
      Problem.new(boxes: boxes, batches: batches, permits: permits, open_permits: open_permits)
    end

    def self.archive
      Archive.new
    end
  end
end
