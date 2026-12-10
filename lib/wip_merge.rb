# frozen_string_literal: true

require_relative "wip_merge/headers"
require_relative "wip_merge/model"
require_relative "wip_merge/ingest"
require_relative "wip_merge/engine"
require_relative "wip_merge/report"

module WipMerge
  VERSION = "1.0.0".freeze

  # One-shot pipeline used by both the CLI and tests/demo runners.
  #
  # @param job_dir [String] directory holding the two factories' source sheets,
  #   sign-off / correction / re-link evidence and prior publications.
  # @param output_dir [String] directory for reports (created if missing).
  # @param config [Hash] optional role/site file mapping.
  # @return [Result] the fully reconciled result (also written to output_dir).
  def self.run(job_dir, output_dir = nil, config = {})
    output_dir ||= File.join(job_dir, "wip_output")
    ingestion = Ingest.run(job_dir, output_dir, config)
    result = Engine.reconcile(ingestion)
    Report.write(result, output_dir)
    result
  end
end
