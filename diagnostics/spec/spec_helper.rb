# frozen_string_literal: true

diagnostics_lib = File.expand_path("../lib", __dir__)
repo_lib = File.expand_path("../../lib", __dir__)
$LOAD_PATH.unshift(diagnostics_lib) unless $LOAD_PATH.include?(diagnostics_lib)
$LOAD_PATH.unshift(repo_lib) unless $LOAD_PATH.include?(repo_lib)

require "backfill"
require "tmpdir"
require "json"

RSpec.configure do |config|
  config.order = "random"
end
