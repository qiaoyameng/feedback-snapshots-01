# frozen_string_literal: true

require_relative 'weight_lineage/version'
require_relative 'weight_lineage/errors'
require_relative 'weight_lineage/decimal_helper'
require_relative 'weight_lineage/conversion'
require_relative 'weight_lineage/contract'
require_relative 'weight_lineage/csv_source'
require_relative 'weight_lineage/state'
require_relative 'weight_lineage/model'
require_relative 'weight_lineage/reporter'
require_relative 'weight_lineage/engine'
require_relative 'weight_lineage/demo'
require_relative 'weight_lineage/cli'

module WeightLineage
  def self.run(task_dir, output_dir = nil, label: 'run', contract_name: 'contract.json')
    Engine.new(
      task_dir: task_dir,
      out_dir: output_dir || File.join(task_dir, 'out'),
      label: label,
      contract_name: contract_name
    ).run
  end
end
