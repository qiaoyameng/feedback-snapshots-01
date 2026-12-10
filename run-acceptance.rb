#!/usr/bin/env ruby
# frozen_string_literal: true

$LOAD_PATH.unshift(File.expand_path("lib", __dir__))

require "meter_reconciliation"

runner = File.expand_path("acceptance/run_acceptance.rb", __dir__)
load runner

exit MeterReconciliation::Acceptance.run! ? 0 : 1
