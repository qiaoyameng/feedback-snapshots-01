module DailyReport
  VERSION = "1.0.0"
  PROJECT_ROOT = File.expand_path("..", __dir__)
  DEFAULT_DATA_DIR = File.join(PROJECT_ROOT, "data")
  DEFAULT_OUTPUT_DIR = File.join(PROJECT_ROOT, "output")
end

require_relative "daily_report/support"
require_relative "daily_report/evidence_store"
require_relative "daily_report/resolver"
require_relative "daily_report/report_render"
require_relative "daily_report/report_builder"
require_relative "daily_report/rename_engine"
require_relative "daily_report/invariants"
require_relative "daily_report/pipeline"
require_relative "daily_report/cli"
